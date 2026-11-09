"""``/api/connections/*`` — the connections routes, dispatched entirely through the
``CredentialResolver``/``Connectable`` protocols (see ``connections/base.py``). Nothing here knows
about Google, Slack, or any other provider — that lives in each connection's resolver.

* ``GET  /api/connections`` — per-user status for every declared connection (requires a principal).
* ``GET  /api/connections/{id}/authorize`` — begin a connection's step-up flow (requires a
  principal — this is *not* login, the caller must already be signed in). 404s if the connection's
  resolver isn't ``Connectable`` (nothing to authorize). Returns the resolver's authorize URL for
  the frontend to open in a popup.
* ``GET  /api/connections/authorize-all`` — begin **one** consent for every connection the caller
  could still connect and whose resolvers can share a screen (``BundleConnectable``): the list
  route reports that set as ``connect_all``, and this route recomputes it rather than trusting the
  client's. 409 when there is nothing to merge.
* ``GET  /api/connections/callback`` — the shared OAuth2 redirect target for every ``Connectable``
  connection. Deliberately *not* behind ``get_principal``: it's a top-level browser navigation
  inside the popup, so it trusts the CSRF *state* row (bound to ``scope_key``/``connection_id`` at
  authorize time) as the authorization check, never a client-supplied value — the state row is also
  how this route learns which connection (and thus which resolver) a given callback belongs to,
  since the provider's redirect carries neither. Renders a tiny page that posts the result to the
  opener and closes — or, when the app names a result page (ADR 0224), keeps the outcome under a
  one-time id and redirects there.
* ``GET  /api/connections/connecting`` — the popup's first page: the app's result page in its
  connecting state, else a plain placeholder. No principal; it shows nothing of anyone's.
* ``GET  /api/connections/results/{id}`` — one callback's outcome for the app's result page. No
  principal, like the callback: the random, short-lived id is the authorization.
* ``DELETE /api/connections/{id}`` — forget a grant (requires a principal).

Connections require base auth to be configured; they are **not** supported under
``RAGBITS_AUTH_DISABLED``, enforced unconditionally by the router-level
:func:`_reject_anonymous` dependency below — not just as a side effect of a resolver's own
credential check failing. Without that separate, explicit check, a server running with auth disabled
*and* real provider credentials configured would let every anonymous caller share the one synthetic
``user_id="dev"`` principal's connection grants: whoever completed a real consent screen would have
their access exposed to every other visitor.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Collection
from html import escape as html_escape
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel
from rb2.ext import Principal
from rb2.ext.config import allowed_origins, base_url, validate_return_to
from rb2.ext.http import database, extension_state, get_principal
from rb2.ext.identity import held_scopes, no_auth_installed

from .base import BundleConnectable, Connectable, ConnectionSpec, Disconnectable, GrantRefused
from .store import EXTENSION_ID, STATE_SHAPE, ConnectionGrantStore, GrantRevoked, PendingAuthorization
from .tools import authorized_for

logger = logging.getLogger(__name__)


def _reject_anonymous(request: Request) -> None:
    """Router-level dependency: 503 every connections route when this server cannot tell users
    apart, regardless of whether real provider credentials also happen to be configured (see the
    module docstring for why this must be independent of any per-resolver check).

    A grant is stored against a person; the no-auth escape hatch collapses everyone into one
    synthetic ``dev`` principal, so every caller would share one set of third-party credentials.

    Asks the *app* rather than the caller, deliberately. ``/api/connections/callback`` is a browser
    landing from the OAuth2 provider: it carries no cookie and no bearer token, and identifies its
    user from the signed ``state`` instead. A gate that resolved a principal here would 401 that
    redirect before it could store the grant the user just consented to — which is why this is not
    ``Depends(get_principal)``. The popup's own pages (``/connecting``, ``/results/{id}``) carry no
    credential either. Every other route in this router resolves a principal of its own, and no
    principal can be anonymous unless the hatch is installed, so the two agree.
    """
    if no_auth_installed(request.app):
        raise HTTPException(
            status_code=503,
            detail="Connections require real authentication",
        )


router = APIRouter(
    prefix="/api/connections",
    tags=["connections"],
    dependencies=[Depends(_reject_anonymous)],
)


def _state(request: Request) -> Any:
    """The connections catalog — this extension's state (ADR 0256); ``None`` before it starts."""
    return extension_state(request, EXTENSION_ID, required=False)


def _catalog(request: Request) -> dict[str, ConnectionSpec]:
    state = _state(request)
    return state.connections() if state is not None else {}


def _connection_or_404(request: Request, connection_id: str) -> ConnectionSpec:
    spec = _catalog(request).get(connection_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown connection: {connection_id!r}")
    return spec


def _scope_key(spec: ConnectionSpec, principal: Principal) -> str:
    """The grant key this caller's connections live under, refused when there isn't one.

    A grant is *private user credential*, and ``scope_key`` is the only thing separating one user's
    from another's. ``Principal.user_id`` is typed ``str`` but is not guaranteed non-empty: an embed
    token is minted from whatever ``user_id`` the host sends (``EmbedTokenRequest`` sets no minimum
    length), so a host embedding the widget for anonymous visitors can mint ``user_id=""`` for all
    of them — and ``tenant_key`` falls back to ``user_id``, so a tenant-scoped resolver is no safer.
    Every such visitor would then share one grant row: whoever completed a real consent screen would
    have their access read, and deletable, by everyone else.

    Refusing is the only sane answer — a per-user credential needs a user, and there is no fallback
    scope that would not be someone else's. The same rule, for the same reason, guards the turn path
    in ``tools._credential_for`` (which degrades to "not connected" rather than raising, because a
    turn is not a request) and ``rb2.settings.router._identified``.
    """
    key = spec.resolver.scope_key_for(user_id=principal.user_id, tenant_id=principal.tenant_key)
    if not key:
        raise HTTPException(status_code=401, detail="connections need an identified user")
    return key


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
    # Whether an administrator has granted this caller the connection's ``required_scope``. Always
    # true for an ungated connection. False means Connect would 403, so the panel renders the reason
    # instead of a button — a user who clicks and gets refused learns nothing about who to ask.
    authorized: bool


class ConnectionsListResponse(BaseModel):
    connections: list[ConnectionStatus]
    # The connections one "Connect all" consent would cover for this caller — every one they are
    # authorized for, not yet connected, and able to share a screen with the others. Empty (no
    # button) when fewer than two qualify: one connection's own Connect already is the whole flow.
    connect_all: list[str] = []


#: The ``connectionId`` a merged consent's popup result carries. Not a connection id — the catalog
#: forbids nothing, so it is chosen to be nothing an app would name a connection.
CONNECT_ALL_ID = "*"


class ConnectionAuthorizeResponse(BaseModel):
    authorize_url: str
    state: str


class PopupResultResponse(BaseModel):
    """A callback's outcome as the app's result page reads it (ADR 0224)."""

    ok: bool
    connection_id: str | None
    reason: str | None
    #: The opener's origin to post ``ragbits:connection-result`` to; ``None`` when none is known.
    origin: str | None
    #: The page the consent started from, checked at authorize time — where a page with no opener
    #: sends the person back (ADR 0225). ``None`` when none is known.
    return_to: str | None = None


_CONNECTING_PAGE = (
    "<!doctype html><meta charset='utf-8'><title>Connecting…</title>"
    "<body style='font:14px system-ui;display:grid;place-items:center;height:90vh'>Connecting…</body>"
)


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------


@router.get("/connecting")
async def connecting_page(request: Request) -> Response:
    """The consent popup's first page, shown while the panel fetches the authorize URL: the app's
    result page in its connecting state when it has one (ADR 0224), else a plain placeholder."""
    if page := _result_page(request):
        return RedirectResponse(f"{page}?state=connecting", status_code=303)
    return HTMLResponse(content=_CONNECTING_PAGE)


@router.get("/results/{result_id}", response_model=PopupResultResponse)
async def read_popup_result(request: Request, response: Response, result_id: str) -> PopupResultResponse:
    """A callback's outcome for the app's result page, once (ADR 0224). No principal, like the
    callback it follows: the random, short-lived id is the authorization. Readable until it expires,
    so a reload or a second read by the page shows the same outcome. Never cached: the reason can
    name an email address. :data:`UNVERIFIED_RESULT` is never stored: it reads as an expired link."""
    response.headers.update(_CALLBACK_HEADERS)
    if result_id == UNVERIFIED_RESULT:
        return PopupResultResponse(ok=False, connection_id=None, reason=_EXPIRED_LINK, origin=None, return_to=None)
    result = await ConnectionGrantStore(database(request)).read_popup_result(result_id)
    if result is None:
        raise HTTPException(
            status_code=404,
            detail="This connection result has expired.",
            headers={"Cache-Control": "no-store"},
        )
    return PopupResultResponse(
        ok=result.ok,
        connection_id=result.connection_id,
        reason=result.reason,
        origin=result.origin,
        return_to=result.return_to,
    )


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
    check gets wrong. One honest cost follows from that, and it is the reason this endpoint is not a
    pure read: the refreshed token is **persisted**, so a healthy connection heals itself here rather
    than on the next turn.

    The connections are probed **concurrently**. Sequentially, an app declaring one connection per
    capability (four Google ones is the shape that prompted this) paid four provider round trips
    end-to-end on every panel load where the tokens had expired — and the panel polls. They are
    independent reads of independent grants, so the fan-out is bounded by the declared catalog and
    the latency is one round trip instead of N.
    """
    catalog = _catalog(request)
    # Refresh-only: a status read may rotate a token, never write back one revoked meanwhile (ADR 0202).
    store = ConnectionGrantStore(database(request), tenant_id=principal.tenant_key, refresh_only=True)
    # Raised, not gathered: an unidentified caller is a 401 for the whole request, not a per-
    # connection degradation — and it must not be swallowed by the per-connection guard below.
    scope_keys = {spec.id: _scope_key(spec, principal) for spec in catalog.values()}

    async def _connected(spec: ConnectionSpec) -> bool:
        scope_key = scope_keys[spec.id]
        try:
            # A non-interactive resolver (e.g. a static API key) has no grant row at all — it is
            # asked with `None` and answers from its own configuration.
            grant = await store.get_grant(scope_key, spec.id) if isinstance(spec.resolver, Connectable) else None
            credential = await spec.resolver.resolve(grant, store=store, scope_key=scope_key, connection_id=spec.id)
            return credential is not None
        except Exception:
            # Reading this one grant can fail for reasons the caller never asked about — e.g. it
            # was encrypted with a since-rotated/removed RAGBITS_CONNECTION_ENCRYPTION_KEY (see
            # ConnectionGrantStore._decode). That must degrade this one connection to
            # "disconnected," never take down the whole list for every other connection — which is
            # also why this returns rather than letting `gather` cancel its siblings.
            logger.exception("Could not determine connected status for %s (%s)", spec.id, scope_key)
            return False

    specs = list(catalog.values())
    connected = await asyncio.gather(*(_connected(spec) for spec in specs))
    # One read for the whole listing rather than one per connection: the answer is a property of
    # the caller, not of any connection, and a page listing eight of them would otherwise evaluate
    # the same scopes eight times.
    held = await held_scopes(request.app, principal)
    statuses = [
        ConnectionStatus(
            id=spec.id,
            display_name=spec.display_name,
            description=spec.description,
            connected=is_connected,
            connectable=isinstance(spec.resolver, Connectable),
            authorized=authorized_for(spec, held),
        )
        for spec, is_connected in zip(specs, connected, strict=True)
    ]
    pending = [spec for spec, status in zip(specs, statuses, strict=True) if not status.connected]
    return ConnectionsListResponse(connections=statuses, connect_all=list(_bundle_of(pending, principal, held)))


def _bundle_of(
    pending: list[ConnectionSpec], principal: Principal, held: Collection[str] | None
) -> dict[str, ConnectionSpec]:
    """The connections one merged consent covers for this caller, or ``{}`` when it would not earn
    its button.

    Of the connections passed (the not-yet-connected ones), those the caller holds the scope for
    (**held** is that caller's scopes, read once by the caller of this function) and whose resolver
    is ``BundleConnectable`` are grouped by bundle key and by grant key; the largest group is the
    answer if it has at least two members, else nothing. Two members is the floor because a
    "Connect all" over one connection is that connection's Connect with a vaguer label — and it must
    not be reachable, because the merged callback tolerates partial consent where the single one
    refuses it. Ties are broken by catalog order, which is what the panel shows.

    A resolver whose key cannot be computed (an unconfigured client) is left out rather than
    failing the list: its own authorize route already answers 503 for it. ``_scope_key`` is not
    guarded — the list route has already refused an unidentified caller for every connection.
    """
    groups: dict[tuple[str, str], dict[str, ConnectionSpec]] = {}
    for spec in pending:
        if not isinstance(spec.resolver, BundleConnectable) or not authorized_for(spec, held):
            continue
        try:
            bundle_key = spec.resolver.bundle_key()
        except RuntimeError:
            continue
        groups.setdefault((bundle_key, _scope_key(spec, principal)), {})[spec.id] = spec
    largest = max(groups.values(), key=len, default={})
    return largest if len(largest) >= 2 else {}  # noqa: PLR2004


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
    if not authorized_for(spec, await held_scopes(request.app, principal)):
        # 403, and before the provider is touched. Letting an ungranted caller through would walk
        # them across a real consent screen at the third party, store a real grant, and unlock
        # nothing — the same "every visible signal reports success and the agent gains nothing"
        # failure that `_warn_if_nothing_consumes` exists to prevent at boot.
        raise HTTPException(
            status_code=403,
            detail=f"Connection {connection_id!r} requires the {spec.required_scope!r} scope — ask an administrator.",
        )
    scope_key = _scope_key(spec, principal)
    # Fenced on the generation read before the provider's URL is built (ADR 0202): a Disconnect landing
    # while this authorize runs refuses the state instead of minting it at the new generation.
    reader = ConnectionGrantStore(database(request), tenant_id=principal.tenant_key)
    fence = {(scope_key, connection_id): await reader.generation(scope_key, connection_id)}
    store = ConnectionGrantStore(database(request), tenant_id=principal.tenant_key, fence=fence)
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
    try:
        await store.save_oauth_state(
            state, scope_key=scope_key, connection_id=connection_id, return_to=validate_return_to(return_to)
        )
    except GrantRevoked as revoked:
        detail = "The connection was disconnected meanwhile — try again."
        raise HTTPException(status_code=409, detail=detail) from revoked
    return ConnectionAuthorizeResponse(authorize_url=authorize_url, state=state)


@router.get("/authorize-all", response_model=ConnectionAuthorizeResponse)
async def authorize_all_connections(
    request: Request,
    return_to: str | None = None,
    principal: Principal = Depends(get_principal),
) -> ConnectionAuthorizeResponse:
    """Begin one consent for every connection the signed-in caller could still connect at once.

    The set is computed here from the caller's real state, never taken from the request: the list
    route's ``connect_all`` is a preview of this answer, and a stale panel (a connection completed in
    another tab, a scope revoked since) simply gets 409 rather than a screen for something it may not
    have. The state row records the whole set, so the callback knows which grants to write.
    """
    catalog = _catalog(request)
    store = ConnectionGrantStore(database(request), tenant_id=principal.tenant_key)
    connected = await list_connections(request, principal)
    pending_ids = {status.id for status in connected.connections if not status.connected}
    held = await held_scopes(request.app, principal)
    members = _bundle_of([spec for spec in catalog.values() if spec.id in pending_ids], principal, held)
    if not members:
        raise HTTPException(status_code=409, detail="There is nothing to connect all at once")
    first = next(iter(members.values()))
    scope_key = _scope_key(first, principal)
    # `_bundle_of` admits nothing but BundleConnectable resolvers; the loop narrows the type it lost.
    resolvers = {id_: spec.resolver for id_, spec in members.items() if isinstance(spec.resolver, BundleConnectable)}
    leader = next(iter(resolvers.values()))
    # Fenced like a single Connect: a Disconnect of any member during this authorize refuses the state.
    fence = {(scope_key, id_): await store.generation(scope_key, id_) for id_ in members}
    store = ConnectionGrantStore(database(request), tenant_id=principal.tenant_key, fence=fence)
    try:
        authorize_url, state = await leader.begin_bundle_authorize(members=resolvers, scope_key=scope_key, store=store)
    except Exception as exc:
        logger.error("Connect-all authorize failed for %s: %s", sorted(members), exc)
        raise HTTPException(status_code=503, detail="Connecting everything at once is not available") from exc
    try:
        await store.save_oauth_state(
            state,
            scope_key=scope_key,
            connection_id=first.id,
            connection_ids=list(members),
            return_to=validate_return_to(return_to),
        )
    except GrantRevoked as revoked:
        detail = "A connection was disconnected meanwhile — try again."
        raise HTTPException(status_code=409, detail=detail) from revoked
    return ConnectionAuthorizeResponse(authorize_url=authorize_url, state=state)


#: On every answer of the callback, whose URL carries the provider's code: kept by no cache, and
#: named to no page the answer leads to.
_CALLBACK_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


@router.get("/callback")
async def connection_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Response:
    """The OAuth2 callback route; :func:`_callback` answers it, never cached nor named as a referrer."""
    response = await _callback(request, code=code, state=state, error=error)
    response.headers.update(_CALLBACK_HEADERS)
    return response


async def _callback(request: Request, *, code: str | None, state: str | None, error: str | None) -> Response:
    """The shared OAuth2 redirect target for every ``Connectable`` connection. Renders a page that
    posts the result to the opener window and closes, or sends the popup to the app's result page
    (ADR 0224). Authorization comes from the single-use
    ``state`` row, never a client-supplied value.

    The role is checked at ``authorize`` and not re-checked here. This route is a browser redirect
    from the provider carrying no session — it identifies its user from the ``state`` row, not a
    principal — so re-reading the directory would mean parsing an identity back out of a scope key.
    Nothing leaks by not doing it: a role revoked mid-flow leaves a stored grant that
    :func:`~rb2.connections.tools.authorized_for` refuses to build tools from and that the panel
    reports as unauthorized. The grant is inert, not live.
    """
    if not state or not STATE_SHAPE.fullmatch(state):
        # No state (or none this server could have minted) to verify who this callback is for —
        # don't touch any grant, nor the database at all.
        return _unverified_result(request, "This connection link is missing its security token.")

    connection_id: str | None = None
    origin: str | None = None
    return_to: str | None = None
    scope_key: str | None = None
    consumed: PendingAuthorization | None = None
    try:
        # Tenant-less on purpose for the state read: this route has no principal, and the state row
        # is what says which tenant the round trip belongs to. The store that writes the grant is
        # rebuilt from it below, so the write can name its scope (ADR 0033).
        consumed = await ConnectionGrantStore(database(request)).consume_oauth_state(state)
        if consumed is None:
            # Single-use and short-lived: already consumed, or the consent screen took longer than
            # the state's TTL. Both are retryable, and saying so is the whole point of the message.
            # Nothing is kept for it: an unverified request writes no row.
            return _unverified_result(request, _EXPIRED_LINK)
        scope_key, connection_id = consumed.scope_key, consumed.connection_id
        origin = _safe_post_origin(consumed.return_to)
        return_to = consumed.return_to
        # Fenced on the generation the state was minted at (ADR 0202): a Disconnect, or an operator
        # unbinding a place, since then means this consent is not kept, whatever the provider says.
        store = ConnectionGrantStore(database(request), tenant_id=consumed.tenant_id, fence=consumed.fence())

        if not scope_key:
            # Defence in depth on the one route that *writes* a grant. `_scope_key` refuses an
            # unidentified caller at authorize time, so no empty-scope state row can be minted any
            # more and the 10-minute TTL clears any that predate this — but a grant written under a
            # scope nobody can be told apart by is the failure this whole guard exists to prevent,
            # and refusing it here costs two lines.
            logger.error("Connection callback carried an empty scope_key (connection=%s) — refused", connection_id)
            return await _popup_result(
                request,
                connection_id=connection_id,
                ok=False,
                origin=origin,
                return_to=return_to,
                reason="This connection could not be linked to your account. Please sign in and try again.",
            )

        if len(consumed.connection_ids) > 1:
            return await _merged_callback(request, consumed, code=code, error=error, origin=origin, store=store)

        spec = _catalog(request).get(connection_id)
        if spec is None or not isinstance(spec.resolver, Connectable):
            # Connection was undeclared/reconfigured between authorize and callback.
            return await _popup_result(
                request,
                connection_id=connection_id,
                ok=False,
                origin=origin,
                return_to=return_to,
                reason="This connection is no longer available on the server.",
            )

        ok = await spec.resolver.handle_callback(
            code=code, error=error, scope_key=scope_key, connection_id=connection_id, store=store
        )
    except GrantRevoked as revoked:
        logger.info("Connection %s: a consent overtaken by a revocation was not kept", connection_id)
        return await _popup_result(
            request, connection_id=connection_id, ok=False, origin=origin, return_to=return_to, reason=str(revoked)
        )
    except GrantRefused as refused:
        # The provider answered, and the answer is still not something to store — a consent screen
        # the user narrowed, most often. The resolver wrote this message for the user, so it is
        # rendered verbatim rather than folded into the generic "declined or rejected" below: the
        # whole point is telling them *which* permission is missing so the retry works.
        logger.info("Connection %s refused a grant: %s", connection_id, refused)
        return await _popup_result(
            request, connection_id=connection_id, ok=False, origin=origin, return_to=return_to, reason=str(refused)
        )
    except Exception:
        # Any unexpected failure (a transient DB error, a malformed provider response) still renders a
        # graceful page instead of a raw framework error — every anticipated failure above already
        # does; this is the catch-all for everything else.
        logger.exception("Connection callback failed unexpectedly (connection=%s)", connection_id)
        # A merged flow's result is keyed on CONNECT_ALL_ID — the panel listens for that, not for
        # the leader's id, and a failure mid-way may already have stored some members' grants, so
        # the refetch it triggers is what shows them.
        merged = consumed is not None and len(consumed.connection_ids) > 1
        return await _popup_result(
            request,
            connection_id=CONNECT_ALL_ID if merged else connection_id,
            ok=False,
            origin=origin,
            return_to=return_to,
            reason="Something went wrong on the server.",
        )

    reason = None if ok else "The connection was declined, or the provider rejected it. You can try again."
    return await _popup_result(
        request, connection_id=connection_id, ok=ok, origin=origin, return_to=return_to, reason=reason
    )


async def _merged_callback(
    request: Request,
    consumed: PendingAuthorization,
    *,
    code: str | None,
    error: str | None,
    origin: str | None,
    store: ConnectionGrantStore,
) -> Response:
    """The callback half of ``authorize-all``: one code, a grant per covered member.

    Members that vanished from the catalog between authorize and callback are dropped from the
    group rather than failing it — the same "no longer available" the single flow answers, applied
    to one member. Success is *any* member connecting; the ones that did not are named, because a
    partial consent is the user's own choice and the panel will show them a Connect button each.
    """
    return_to = consumed.return_to
    catalog = _catalog(request)
    members: dict[str, BundleConnectable] = {}
    for connection_id in consumed.connection_ids:
        spec = catalog.get(connection_id)
        if spec is not None and isinstance(spec.resolver, BundleConnectable):
            members[connection_id] = spec.resolver
    if not members:
        return await _popup_result(
            request,
            connection_id=CONNECT_ALL_ID,
            ok=False,
            origin=origin,
            return_to=return_to,
            reason="These connections are no longer available on the server.",
        )
    leader = next(iter(members.values()))
    granted = await leader.handle_bundle_callback(
        code=code, error=error, members=members, scope_key=consumed.scope_key, store=store
    )
    left_out = [catalog[connection_id].display_name for connection_id, ok in granted.items() if not ok]
    if not any(granted.values()):
        reason = "The connections were declined, or the provider rejected them. You can try again."
        return await _popup_result(
            request, connection_id=CONNECT_ALL_ID, ok=False, origin=origin, return_to=return_to, reason=reason
        )
    reason = None
    if left_out:
        reason = f"Not connected, because their permissions were not granted: {', '.join(left_out)}."
    return await _popup_result(
        request, connection_id=CONNECT_ALL_ID, ok=True, origin=origin, return_to=return_to, reason=reason
    )


@router.delete("/{connection_id}")
async def disconnect_connection(
    connection_id: str, request: Request, principal: Principal = Depends(get_principal)
) -> dict[str, bool]:
    """Forget this scope's grant for a connection. 404s for a non-``Connectable`` resolver, exactly as
    ``authorize`` does: a connection with no consent flow has no grant to forget either, and the same
    question ("is this connection interactive?") must not get two different answers.

    Deliberately **not** gated on ``required_scope`` (ADR 0074), unlike ``authorize``. The two are not
    symmetric: the role decides whether an administrator lets this person *use* the connection, and
    withdrawing your own third-party credential is not a use of it. Gating this would strand a user
    whose role was revoked with a live grant at the provider and no way to take it back — the
    opposite of what revoking the role was for.

    A ``Disconnectable`` resolver is told afterwards, grant or no grant: its grant may have stood for
    something the store does not hold (an identity link, ADR 0186), and that something must go too.
    Its failure is logged and does not undo a disconnect that has already happened.
    """
    spec = _connection_or_404(request, connection_id)
    if not isinstance(spec.resolver, Connectable):
        raise HTTPException(status_code=404, detail=f"Connection {connection_id!r} has nothing to disconnect")
    scope_key = _scope_key(spec, principal)
    store = ConnectionGrantStore(database(request), tenant_id=principal.tenant_key)
    deleted = await store.delete_grant(scope_key, connection_id)
    if isinstance(spec.resolver, Disconnectable):
        try:
            await spec.resolver.on_disconnect(scope_key=scope_key, connection_id=connection_id, store=store)
        except Exception:
            logger.exception("Connection %s on_disconnect failed for %s", connection_id, scope_key)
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


def _script_literal(value: Any) -> str:
    """JSON, safe to inline inside a ``<script>`` block.

    ``json.dumps`` escapes for a JSON *document*, not for an HTML one: it passes ``<`` through
    verbatim, so a string containing ``</script>`` closes the tag it is sitting in and everything
    after it is markup. The ``<p>`` body below is ``html_escape``d; this half was not.

    Nothing routed here is attacker-controlled *today* — every ``reason`` is a literal or a
    :class:`~rb2.connections.base.GrantRefused` message built from the app's own declared scopes.
    But ``GrantRefused`` is a public seam that explicitly invites a resolver to write prose for the
    user, and a third-party resolver folding a provider's error body into that message is all it
    takes. Escaping at the one place that renders it is cheaper than trusting every future resolver.

    ``\\u2028``/``\\u2029`` are line terminators in JavaScript but not in JSON — legal inside a JSON
    string, and a syntax error once inlined as source.
    """
    return json.dumps(value).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


#: The result id the app's result page is sent to when the callback verified nothing: never a stored
#: one, so the page says the link expired, and an unverified request costs no write.
UNVERIFIED_RESULT = "unverified"
_EXPIRED_LINK = "This connection link has expired or was already used. Close this window and click Connect again."


def _unverified_result(request: Request, reason: str) -> Response:
    """End a callback that carried no usable ``state``, writing nothing: on the app's result page, which
    finds no such result, or on the plain page saying ``reason``."""
    if page := _result_page(request):
        return RedirectResponse(f"{page}?result={UNVERIFIED_RESULT}", status_code=303)
    return _popup_result_response(connection_id=None, ok=False, origin=None, reason=reason)


def _result_page(request: Request) -> str | None:
    """The app's result page as an absolute URL on ``BASE_URL``, else ``None``.

    Absolute on purpose: a provider may call back on another origin (a channel's public ingress,
    under a path prefix), where the app's pages, its assets and the person's session are not
    served. ``BASE_URL`` is where they are, and where the opener lives.
    """
    state = _state(request)
    page = state.result_page if state is not None else None
    return f"{base_url().rstrip('/')}{page}" if page else None


async def _popup_result(
    request: Request,
    *,
    connection_id: str | None,
    ok: bool,
    origin: str | None,
    reason: str | None = None,
    return_to: str | None = None,
) -> Response:
    """End the popup's round trip: on the app's result page when it has one (ADR 0224), the
    outcome kept under a one-time id so no reason text reaches a URL; else on the plain page."""
    if page := _result_page(request):
        try:
            result_id = await ConnectionGrantStore(database(request)).save_popup_result(
                ok=ok, connection_id=connection_id, reason=reason, origin=origin, return_to=return_to
            )
        except Exception:
            # The outcome stands whether or not it could be kept for the page — a grant may already
            # be stored — so the plain page says it rather than a 500 saying nothing.
            logger.exception("Connection %s: could not keep the popup result; showing the plain page", connection_id)
        else:
            return RedirectResponse(f"{page}?result={result_id}", status_code=303)
    return _popup_result_response(connection_id=connection_id, ok=ok, origin=origin, reason=reason, return_to=return_to)


def _popup_result_response(
    *,
    connection_id: str | None,
    ok: bool,
    origin: str | None,
    reason: str | None = None,
    return_to: str | None = None,
) -> HTMLResponse:
    """Render the popup's result page. Posts a typed result to the opener only when a safe target
    origin is known (never ``"*"``).

    A success closes itself immediately. A **failure stays open and says why**: it is otherwise a
    window that silently vanishes, leaving the panel to report "not connected" with no explanation —
    and the most common failure, an expired CSRF state (10 minutes; a slow consent screen is enough),
    is one the user can simply retry. The opener is still notified either way, so the panel refreshes.

    A success *with* a ``reason`` — a merged consent the user narrowed, so some connections were
    left out — also stays open: the note is the only place the user learns which ones, and a
    window that closed on it would have said nothing.

    With no opener — a consent run in the tab itself (ADR 0225) — there is no window to close: a
    clean success goes straight back to ``return_to``, and any other outcome offers a link back.
    ``return_to`` was checked against the allowed origins when the consent began.
    """
    if origin is not None:
        message = _script_literal(
            {"type": "ragbits:connection-result", "connectionId": connection_id, "ok": ok, "reason": reason}
        )
        post = f"window.opener && window.opener.postMessage({message}, {_script_literal(origin)});"
    else:
        post = ""
    clean = ok and reason is None
    close = "window.close();" if clean else ""
    text = reason or ("You can close this window." if ok else "Connection failed.")
    body = f"<p>{html_escape(text)}</p>"
    if return_to:
        body += f"<p id='back' hidden><a href='{html_escape(return_to)}'>Back to where you were</a></p>"
        back = _script_literal(return_to)
        home = f"location.replace({back});" if clean else "document.getElementById('back').hidden=false;"
        # Runs after the body: the link it reveals has to exist.
        leave = f"<script>if(!window.opener){{{home}}}</script>"
    else:
        leave = ""
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Connecting…</title></head>"
        f"<body><script>{post}{close}</script>{body}{leave}</body></html>"
    )
    return HTMLResponse(content=html)
