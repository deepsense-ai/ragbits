"""Connections a shared place holds (ADR 0202): what an operator binds to a place's own account, and
what unbinding it takes away.

A place (ADR 0197) is an account nobody signs in as, so it never runs a consent of its own. What it
holds depends on whose credential a connection is (:func:`~rb2.connections.base.credential_scope`):

- **per account** — the place gets a grant of its own, under its own key, by a consent an operator
  completes for it (:func:`bind`, which mints the state; the shared callback writes the grant). It is
  isolated by construction: no other place's key, and no person's, reaches it. Unbinding revokes it —
  the grant deleted, its generation bumped and its pending consents dropped in one transaction — so
  neither a consent begun earlier nor a refresh in flight can bring it back.
- **shared** — a tenant-wide grant or a static project key serves every account of the tenant through
  one key, so a place gets it only through a binding row of its own (``place_bindings``), written
  deliberately. Unbinding deletes that row and never the shared credential, which may serve others.
- a resolver that gives no key for an account is never bindable.

Disabling a place (:func:`suspend`) drops every consent pending for it and keeps what it holds, so
enabling it again restores exactly that and nothing begun before it was disabled completes.

The checks that admit a turn are not here: :mod:`rb2.connections.tools` applies the same rule on
every turn and on :func:`~rb2.connections.tools.connection_credential`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

from rb2.db import Database

from .base import Connectable, ConnectionSpec, CredentialScope, credential_scope
from .store import ConnectionGrantStore, GrantRevoked
from .tools import authorized_for

logger = logging.getLogger(__name__)


class PlaceBindingRefused(ValueError):
    """An operator's binding the catalog will not make; ``str(exc)`` is the sentence to show them."""


@dataclass(frozen=True)
class PlaceConnection:
    """One connection as a place holds it: whose credential it is, whether it is bound to the place,
    whether the place holds the scope that gates it, and whether a credential is there to use — a
    place's own grant, or for a shared credential, the tenant's grant or the static key. ``effective``
    is all of those: what the place's next turn actually reaches."""

    connection_id: str
    display_name: str
    credential: CredentialScope | None
    bound: bool
    authorized: bool
    available: bool

    @property
    def effective(self) -> bool:
        return self.bound and self.authorized and self.available

    def as_dict(self) -> dict[str, Any]:
        return {
            "connection": self.connection_id,
            "name": self.display_name,
            "credential": self.credential,
            "bound": self.bound,
            "authorized": self.authorized,
            "available": self.available,
            "effective": self.effective,
        }


async def connections_of(
    catalog: Mapping[str, ConnectionSpec],
    db: Database,
    *,
    tenant_id: str,
    account_id: str,
    scopes: Collection[str] | None,
    exclude: Collection[str] = (),
) -> list[PlaceConnection]:
    """Every declared connection a place could hold, as it holds it now — read only, never refreshed."""
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    listed: list[PlaceConnection] = []
    for connection_id, spec in sorted(catalog.items()):
        if connection_id in exclude:
            continue
        scope = credential_scope(spec.resolver)
        try:
            key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
        except Exception:
            # A resolver's bug must not take the whole listing down: this one is held by no place.
            logger.exception("Connection %s: no grant key for place %s", connection_id, account_id)
            scope, key = None, ""
        connectable = isinstance(spec.resolver, Connectable)
        if scope == "account":
            bound = available = bool(key) and await store.get_grant(key, connection_id) is not None
        elif scope == "shared":
            bound = await store.shared_binding(account_id, connection_id) is not None
            available = await _shared_available(spec, store, key, connection_id, connectable=connectable)
        else:
            bound = available = False
        listed.append(
            PlaceConnection(
                connection_id=connection_id,
                display_name=spec.display_name,
                credential=scope,
                bound=bound,
                authorized=authorized_for(spec, scopes),
                available=available,
            )
        )
    return listed


async def bind(
    catalog: Mapping[str, ConnectionSpec],
    db: Database,
    *,
    tenant_id: str,
    account_id: str,
    connection_id: str,
    scopes: Collection[str] | None,
    by: str,
    admitted: Callable[[], Awaitable[bool]],
) -> dict[str, Any]:
    """Bind ``connection_id`` to a place: for a per-account credential, the provider's authorize URL
    of a consent bound to the place's key (``{"authorize_url": ...}``); for a shared one, the binding
    row (``{"bound": "shared"}``). Refused — :class:`PlaceBindingRefused` — for an unknown connection,
    one the place does not hold the scope of, or one no place can hold.

    ``admitted`` answers, fresh, whether the place is enabled. It is asked only *after* every
    generation the binding is fenced on has been read: a disable sets the place's disabled bit before
    it bumps the place's generation, so a disable in any gap is either seen by ``admitted`` or moves a
    generation the landing write is fenced on — never missed."""
    spec = catalog.get(connection_id)
    if spec is None:
        raise PlaceBindingRefused(f"There is no connection {connection_id!r} on this server.")
    if not authorized_for(spec, scopes):
        raise PlaceBindingRefused(f"The place does not hold {spec.required_scope!r} — grant it with its access first.")
    scope = credential_scope(spec.resolver)
    reader = ConnectionGrantStore(db, tenant_id=tenant_id)
    # Every generation that could revoke this binding is read *before* anything is begun — the place's
    # own (bumped when it is disabled) and the connection's (bumped by an unbind) — and the write that
    # lands it (the binding row, or the consent's state) is refused if any has moved since: a disable or
    # an unbind racing this bind wins, whichever side of the provider's authorize URL it lands on.
    try:
        return await _bound_with_fence(spec, db, scope, reader, tenant_id, account_id, connection_id, by, admitted)
    except GrantRevoked as revoked:
        raise PlaceBindingRefused(
            "The place was disabled or the connection unbound while this binding was being made — bind it again."
        ) from revoked


async def _bound_with_fence(  # noqa: PLR0913 — one binding, field by field
    spec: ConnectionSpec,
    db: Database,
    scope: CredentialScope | None,
    reader: ConnectionGrantStore,
    tenant_id: str,
    account_id: str,
    connection_id: str,
    by: str,
    admitted: Callable[[], Awaitable[bool]],
) -> dict[str, Any]:
    fence = {reader.place_fence_key(account_id): await reader.place_generation(account_id)}
    if scope == "shared":
        binding = reader.binding_fence_key(account_id, connection_id)
        fence[binding] = await reader.generation(*binding)
        if not await admitted():
            raise PlaceBindingRefused("Enable the place before binding a connection to it.")
        store = ConnectionGrantStore(db, tenant_id=tenant_id, fence=fence)
        await store.bind_shared(account_id, connection_id, by=by)
        logger.info("Connection %s: shared credential bound to place %s by %s", connection_id, account_id, by)
        return {"bound": "shared"}
    if scope is None or not isinstance(spec.resolver, Connectable):
        raise PlaceBindingRefused(f"Connection {connection_id!r} cannot be held by a place.")
    key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
    fence[(key, connection_id)] = await reader.generation(key, connection_id)
    if not await admitted():
        raise PlaceBindingRefused("Enable the place before binding a connection to it.")
    store = ConnectionGrantStore(db, tenant_id=tenant_id, fence=fence)
    authorize_url, state = await spec.resolver.begin_authorize(scope_key=key, connection_id=connection_id, store=store)
    await store.save_oauth_state(state, scope_key=key, connection_id=connection_id, return_to=None)
    logger.info("Connection %s: consent for place %s begun by %s", connection_id, account_id, by)
    return {"authorize_url": authorize_url}


async def unbind(
    catalog: Mapping[str, ConnectionSpec], db: Database, *, tenant_id: str, account_id: str, connection_id: str
) -> bool:
    """Take ``connection_id`` from a place: its own grant revoked (with every pending consent), or its
    binding of a shared credential deleted — never the shared credential. Whether anything was held."""
    spec = catalog.get(connection_id)
    if spec is None:
        raise PlaceBindingRefused(f"There is no connection {connection_id!r} on this server.")
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    if credential_scope(spec.resolver) == "shared":
        return await store.unbind_shared(account_id, connection_id)
    key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
    return bool(key) and await store.delete_grant(key, connection_id)


async def suspend(catalog: Mapping[str, ConnectionSpec], db: Database, *, tenant_id: str, account_id: str) -> None:
    """A place was disabled: every consent pending for it is dropped and every refresh in flight
    fenced off; what it holds is kept, to come back when it is enabled again."""
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    await store.suspend_place(account_id)
    for connection_id, spec in catalog.items():
        if credential_scope(spec.resolver) != "account":
            continue
        key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
        if key:
            await store.revoke_pending(key, connection_id)


async def _shared_available(
    spec: ConnectionSpec, store: ConnectionGrantStore, key: str, connection_id: str, *, connectable: bool
) -> bool:
    """Whether a shared credential is there at all: the tenant's grant for a consent flow, the key
    itself for a static one (asked without a grant — a static resolver keeps none)."""
    if connectable:
        return bool(key) and await store.get_grant(key, connection_id) is not None
    try:
        return await spec.resolver.resolve(None, store=store, scope_key=key, connection_id=connection_id) is not None
    except Exception:
        logger.exception("Connection %s: could not tell whether its shared credential is configured", connection_id)
        return False
