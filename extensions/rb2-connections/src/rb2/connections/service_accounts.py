"""Connections a service account holds (ADR 0202): what an operator binds to a service account, and
what unbinding it takes away.

A service account (ADR 0197) is an account nobody signs in as, so it never runs a consent of its own. What it
holds depends on whose credential a connection is (:func:`~rb2.connections.base.credential_scope`):

- **per account** — the service account gets a grant of its own, under its own key, by a consent an operator
  completes for it (:func:`bind`, which mints the state; the shared callback writes the grant). It is
  isolated by construction: no other service account's key, and no person's, reaches it. Unbinding revokes it —
  the grant deleted, its generation bumped and its pending consents dropped in one transaction — so
  neither a consent begun earlier nor a refresh in flight can bring it back.
- **shared** — a tenant-wide grant or a static project key serves every account of the tenant through
  one key, so a service account gets it only through a binding row of its own (``service_account_bindings``), written
  deliberately. Unbinding deletes that row and never the shared credential, which may serve others.
- a resolver that gives no key for an account is never bindable.

Disabling a service account (:func:`suspend`) drops every consent pending for it and keeps what it holds, so
enabling it again restores exactly that and nothing begun before it was disabled completes.

The checks that admit a turn are not here: :mod:`rb2.connections.tools` applies the same rule on
every turn and on :func:`~rb2.connections.tools.connection_credential`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from rb2.db import Database

from .base import (
    Connectable,
    ConnectionSpec,
    CredentialScope,
    PassivePresence,
    credential_scope,
    service_account_resolver,
)
from .store import ConnectionGrantStore, GrantRevoked, ServiceAccountEvent
from .tools import authorized_for

logger = logging.getLogger(__name__)


class ServiceAccountBindingRefused(ValueError):
    """An operator's binding the catalog will not make; ``str(exc)`` is the sentence to show them."""


#: A service account connection's lifecycle state (ADR 0210), one word each, in the order they are decided:
#: the scope not held; bound but its shared credential not set up; bound, its credential's presence
#: unknown (a resolver that cannot say without resolving); bound, and the credential could not
#: be resolved or refreshed the last time a turn tried (still bound); bound and present (``connected``
#: — which says nothing of the provider's health, unknown here); a consent begun and not finished;
#: taken away by an operator; never bound.
STATES = (
    "missing_permission",
    "not_configured",
    "unknown",
    "unavailable",
    "connected",
    "pending",
    "revoked",
    "unbound",
)


@dataclass(frozen=True)
class ServiceAccountConnection:
    """One connection as a service account holds it: whose credential it is, whether it is bound to the service account,
    whether the service account holds the scope that gates it, and whether a credential is there to use — a
    service account's own grant, or for a shared credential, the tenant's grant or the static key. ``effective``
    is all of those: what the service account's next turn actually reaches. ``available`` is that a credential
    is *present*, never that the provider answers — nothing here knows that (``provider_health`` is
    always ``unknown``). What turns observed is evidence beside it, each only while its fence is
    current: ``last_credential`` (the credential resolved or not) and ``last_call`` (the last tool call
    answered or raised — not provider health either: a tool may fail before reaching the provider).
    ``pending_until`` is when a consent an operator began expires, ``last_event`` the last operator
    decision about it; ``state`` names the lifecycle (``STATES``)."""

    connection_id: str
    display_name: str
    credential: CredentialScope | None
    bound: bool
    authorized: bool
    #: ``None`` — unknown: the resolver cannot say without resolving, which a listing never does.
    available: bool | None
    required_scope: str | None = None
    connectable: bool = False
    pending_until: datetime | None = None
    #: The named shared credentials an operator picks from (ADR 0211) — ``{id, label, configured}``,
    #: labels only — and the one this service account's binding chose.
    choices: tuple[Mapping[str, Any], ...] = ()
    choice: str | None = None
    last_event: Mapping[str, Any] | None = None
    last_credential: Mapping[str, Any] | None = None
    last_call: Mapping[str, Any] | None = None

    @property
    def effective(self) -> bool:
        return self.bound and self.authorized and self.available is True

    @property
    def state(self) -> str:
        if not self.authorized:
            return "missing_permission"
        if self.bound and self.available is False:
            return "not_configured"
        if self.bound and self.available is None:
            return "unknown"
        if self.bound:
            failed = self.last_credential is not None and self.last_credential.get("outcome") == "unresolved"
            return "unavailable" if failed else "connected"
        if self.pending_until is not None:
            return "pending"
        if self.last_event is not None and self.last_event.get("event") in ("revoked", "unbound"):
            return "revoked"
        return "unbound"

    def as_dict(self) -> dict[str, Any]:
        return {
            "connection": self.connection_id,
            "name": self.display_name,
            "credential": self.credential,
            "bound": self.bound,
            "authorized": self.authorized,
            "available": self.available,
            "effective": self.effective,
            "state": self.state,
            "required_scope": self.required_scope,
            "connectable": self.connectable,
            "pending_until": _iso(self.pending_until),
            "choices": [dict(choice) for choice in self.choices],
            "choice": self.choice,
            "last_event": _stamped(self.last_event),
            "last_credential": _stamped(self.last_credential),
            "last_call": _stamped(self.last_call),
            "provider_health": "unknown",
        }


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _stamped(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    shown = {name: value for name, value in row.items() if name not in ("fence", "tenant_id")}
    return {**shown, "at": _iso(row.get("at"))}


async def connections_of(
    catalog: Mapping[str, ConnectionSpec],
    db: Database,
    *,
    tenant_id: str,
    account_id: str,
    scopes: Collection[str] | None,
    exclude: Collection[str] = (),
) -> list[ServiceAccountConnection]:
    """Every declared connection a service account could hold, as it holds it now — read only, never refreshed."""
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    listed: list[ServiceAccountConnection] = []
    for connection_id, spec in sorted(catalog.items()):
        if connection_id in exclude:
            continue
        scope = credential_scope(spec.resolver)
        try:
            key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
        except Exception:
            # A resolver's bug must not take the whole listing down: this one is held by no service_account.
            logger.exception("Connection %s: no grant key for service account %s", connection_id, account_id)
            scope, key = None, ""
        connectable = isinstance(spec.resolver, Connectable)
        pending = None
        choice: str | None = None
        choices: tuple[Mapping[str, Any], ...] = ()
        if scope == "account":
            bound = available = bool(key) and await store.get_grant(key, connection_id) is not None
            pending = await store.pending_consent(key, connection_id) if key and not bound else None
        elif scope == "shared":
            binding = await store.shared_binding(account_id, connection_id)
            bound = binding is not None
            chosen = service_account_resolver(spec, binding) if bound else spec.resolver
            # Presence is read passively — a stored grant, or a static key's configuration — and is
            # ``None`` (unknown) for any other resolver, which a listing never calls (ADR 0211).
            available = (
                await _present(chosen, store, account_id, tenant_id, connection_id) if chosen is not None else False
            )
            choice = (binding or {}).get("choice")
            listed_choices = []
            for choice_id, named in spec.shared_credentials.items():
                configured = await _present(named.resolver, store, account_id, tenant_id, connection_id)
                listed_choices.append({"id": choice_id, "label": named.label, "configured": configured})
            choices = tuple(listed_choices)
        else:
            bound = available = False
        listed.append(
            ServiceAccountConnection(
                connection_id=connection_id,
                display_name=spec.display_name,
                credential=scope,
                bound=bound,
                authorized=authorized_for(spec, scopes),
                available=available,
                required_scope=spec.required_scope,
                connectable=connectable,
                pending_until=pending,
                choices=choices,
                choice=choice,
                last_event=await store.service_account_event(account_id, connection_id) if scope else None,
                last_credential=await store.service_account_result(account_id, connection_id, "credential")
                if scope
                else None,
                last_call=await store.service_account_result(account_id, connection_id, "call") if scope else None,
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
    credential: str | None = None,
) -> dict[str, Any]:
    """Bind ``connection_id`` to a service account: for a per-account credential, the provider's authorize URL
    of a consent bound to the service account's key (``{"authorize_url": ...}``); for a shared one, the binding
    row (``{"bound": "shared"}``). Refused — :class:`ServiceAccountBindingRefused` — for an unknown connection,
    one the service account does not hold the scope of, or one no service account can hold.

    ``admitted`` answers, fresh, whether the service account is enabled. It is asked only *after* every
    generation the binding is fenced on has been read: a disable sets the service account's disabled bit before
    it bumps the service account's generation, so a disable in any gap is either seen by ``admitted`` or moves a
    generation the landing write is fenced on — never missed."""
    spec = catalog.get(connection_id)
    if spec is None:
        raise ServiceAccountBindingRefused(f"There is no connection {connection_id!r} on this server.")
    if not authorized_for(spec, scopes):
        raise ServiceAccountBindingRefused(
            f"The service account does not hold {spec.required_scope!r} — grant it with its access first."
        )
    scope = credential_scope(spec.resolver)
    if spec.shared_credentials:
        if credential not in spec.shared_credentials:
            names = ", ".join(sorted(spec.shared_credentials))
            raise ServiceAccountBindingRefused(f"Choose which {spec.display_name} credential to bind: one of {names}.")
    elif credential is not None:
        raise ServiceAccountBindingRefused(f"{spec.display_name} has one credential; there is nothing to choose.")
    reader = ConnectionGrantStore(db, tenant_id=tenant_id)
    # Every generation that could revoke this binding is read *before* anything is begun — the service account's
    # own (bumped when it is disabled) and the connection's (bumped by an unbind) — and the write that
    # lands it (the binding row, or the consent's state) is refused if any has moved since: a disable or
    # an unbind racing this bind wins, whichever side of the provider's authorize URL it lands on.
    try:
        return await _bound_with_fence(
            spec, db, scope, reader, tenant_id, account_id, connection_id, by, admitted, credential
        )
    except GrantRevoked as revoked:
        raise ServiceAccountBindingRefused(
            "The service account was disabled or the connection unbound while this binding was being made — "
            "bind it again."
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
    credential: str | None = None,
) -> dict[str, Any]:
    fence = {reader.service_account_fence_key(account_id): await reader.service_account_generation(account_id)}
    if scope == "shared":
        binding = reader.binding_fence_key(account_id, connection_id)
        fence[binding] = await reader.generation(*binding)
        if not await admitted():
            raise ServiceAccountBindingRefused("Enable the service account before binding a connection to it.")
        store = ConnectionGrantStore(db, tenant_id=tenant_id, fence=fence)
        await store.bind_shared(account_id, connection_id, by=by, **({"choice": credential} if credential else {}))
        logger.info(
            "Connection %s: shared credential %s bound to service account %s by %s",
            connection_id,
            credential,
            account_id,
            by,
        )
        return {"bound": "shared", "credential": credential} if credential else {"bound": "shared"}
    if scope is None or not isinstance(spec.resolver, Connectable):
        raise ServiceAccountBindingRefused(f"Connection {connection_id!r} cannot be held by a service account.")
    key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
    fence[(key, connection_id)] = await reader.generation(key, connection_id)
    if not await admitted():
        raise ServiceAccountBindingRefused("Enable the service account before binding a connection to it.")
    store = ConnectionGrantStore(db, tenant_id=tenant_id, fence=fence)
    authorize_url, state = await spec.resolver.begin_authorize(scope_key=key, connection_id=connection_id, store=store)
    await store.save_oauth_state(
        state,
        scope_key=key,
        connection_id=connection_id,
        return_to=None,
        service_account=ServiceAccountEvent(account_id, by),
    )
    logger.info("Connection %s: consent for service account %s begun by %s", connection_id, account_id, by)
    return {"authorize_url": authorize_url}


async def unbind(
    catalog: Mapping[str, ConnectionSpec],
    db: Database,
    *,
    tenant_id: str,
    account_id: str,
    connection_id: str,
    by: str | None = None,
) -> bool:
    """Take ``connection_id`` from a service account: its own grant revoked (with every pending consent), or its
    binding of a shared credential deleted — never the shared credential. Whether anything was held.
    Recorded as the operator's ``revoked`` / ``unbound`` when something was."""
    spec = catalog.get(connection_id)
    if spec is None:
        raise ServiceAccountBindingRefused(f"There is no connection {connection_id!r} on this server.")
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    if credential_scope(spec.resolver) == "shared":
        return await store.unbind_shared(account_id, connection_id, by=by)
    key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
    return bool(key) and await store.delete_grant(
        key, connection_id, service_account=ServiceAccountEvent(account_id, by)
    )


async def cancel_consent(
    catalog: Mapping[str, ConnectionSpec],
    db: Database,
    *,
    tenant_id: str,
    account_id: str,
    connection_id: str,
    by: str | None = None,
) -> bool:
    """Drop every consent pending for a service account's own grant of ``connection_id`` and bump its generation
    in one transaction, so a callback for one of them — or a refresh in flight — lands nothing; a
    grant already there is kept. Whether one was pending."""
    spec = catalog.get(connection_id)
    if spec is None:
        raise ServiceAccountBindingRefused(f"There is no connection {connection_id!r} on this server.")
    if credential_scope(spec.resolver) != "account":
        raise ServiceAccountBindingRefused(
            "Only a service account's own consent can be pending; a shared credential has none."
        )
    key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
    if not key:
        return False
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    return await store.cancel_pending(key, connection_id, service_account=ServiceAccountEvent(account_id, by))


async def suspend(catalog: Mapping[str, ConnectionSpec], db: Database, *, tenant_id: str, account_id: str) -> None:
    """A service account was disabled: every consent pending for it is dropped and every refresh in flight
    fenced off; what it holds is kept, to come back when it is enabled again."""
    store = ConnectionGrantStore(db, tenant_id=tenant_id)
    await store.suspend_service_account(account_id)
    for connection_id, spec in catalog.items():
        if credential_scope(spec.resolver) != "account":
            continue
        key = spec.resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
        if key:
            await store.revoke_pending(key, connection_id)


async def _present(
    resolver: Any, store: ConnectionGrantStore, account_id: str, tenant_id: str, connection_id: str
) -> bool | None:
    """Whether a shared credential is there, read without resolving it (ADR 0211): the stored grant
    under *this* resolver's own key for a consent flow, the configuration for a resolver that can say
    so passively (:class:`~rb2.connections.base.PassivePresence`) — and ``None``, unknown, for any
    other, which is never asked to resolve here (it might call a vault or refresh a token)."""
    try:
        if isinstance(resolver, Connectable):
            key = resolver.scope_key_for(user_id=account_id, tenant_id=tenant_id)
            return bool(key) and await store.get_grant(key, connection_id) is not None
        if isinstance(resolver, PassivePresence):
            return bool(resolver.configured())
    except Exception:
        logger.exception("Connection %s: could not tell whether its shared credential is configured", connection_id)
        return False
    return None
