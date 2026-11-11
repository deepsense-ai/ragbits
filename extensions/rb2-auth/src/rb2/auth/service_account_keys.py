"""Service account keys (ADR 0266): the one HTTP credential a service account has.

ADR 0220 gave a service account no credential at all: it was reached only through a location's identity,
and every HTTP credential naming one was refused. A machine client of an MCP channel — a CI job, another
agent, a scheduled workflow — is exactly a caller that is not a person and has no transport vouching for
it, so it needs one. A key is minted by an operator from the console for a named account, shown once,
stored as a digest, accepted only under the resource it was minted for, and revoked by deleting it.

Who the key resolves to is the account's current record, read on every request: its roles, its disabled
bit, and the project's access row through :func:`~rb2.auth.identity._project_access` — the same end
every credential meets. Disabling the account stops every key at once; deleting it removes them.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import Request
from rb2.ext import Principal
from rb2.ext.http import database
from rb2.ext.identity import (
    ORIGIN_MANUAL,
    SERVICE_ACCOUNT,
    Absent,
    IdentityOutcome,
    LinkRefused,
    Rejected,
    ServiceAccountKey,
)

from . import bearers
from .session_store import SERVICE_ACCOUNT_KIND, account_kind
from .tables import AUTH, SERVICE_ACCOUNT_KEYS, USERS, now_utc

if TYPE_CHECKING:
    from rb2.db import Database, ReadView, WriteView

logger = logging.getLogger(__name__)

_BEARER_PREFIX = "bearer "
#: The longest label a key carries — a name for a person to tell keys apart, not a description.
MAX_LABEL = 80
#: ``last_used_at`` is written at most this often per key: a busy client must not turn every request
#: into a write transaction.
_LAST_USED_RESOLUTION = timedelta(minutes=1)


def _stamp(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else str(value) if value else None


def key_of(key_id: str, row: dict[str, Any]) -> ServiceAccountKey:
    return ServiceAccountKey(
        id=key_id,
        tenant_key=str(row.get("tenant_key") or ""),
        service_account=str(row.get("service_account") or ""),
        label=str(row.get("label") or ""),
        resource=str(row.get("resource") or ""),
        prefix=str(row.get("prefix") or ""),
        created_at=_stamp(row.get("created_at")),
        created_by=row.get("created_by"),
        last_used_at=_stamp(row.get("last_used_at")),
    )


def mint_in(  # noqa: PLR0913 — one key, field by field
    txn: WriteView,
    *,
    tenant_key: str,
    service_account: str,
    label: str,
    resource: str,
    by: str,
    roles: Sequence[str],
    origin_source: str | None,
) -> tuple[ServiceAccountKey, str]:
    """Mint a key in the transaction that makes its account, when the tenant has none of that name."""
    from .identity import LinkedIdentityDirectory

    label = label.strip()
    if not label or len(label) > MAX_LABEL:
        raise LinkRefused(f"A key needs a label of 1 to {MAX_LABEL} characters.")
    canonical = bearers.canonical_resource(resource)
    if canonical is None:
        raise LinkRefused("A key is minted for an endpoint on this server.")
    account, _ = LinkedIdentityDirectory._ensure_service_account_in(
        txn, tenant_key, service_account.strip(), list(roles), ORIGIN_MANUAL, origin_source
    )
    key_id, bearer, digest = bearers.mint(bearers.KEY_PREFIX)
    row = {
        "tenant_key": tenant_key,
        "user_id": account.user_id,
        "service_account": account.name,
        "label": label,
        "resource": canonical,
        "digest": digest,
        "prefix": bearers.display_prefix(bearer),
        "created_at": now_utc(),
        "created_by": by,
        "last_used_at": None,
    }
    txn.put(SERVICE_ACCOUNT_KEYS, (key_id,), row)
    return key_of(key_id, row), bearer


def keys_in(view: ReadView, tenant_key: str, resource: str | None) -> list[ServiceAccountKey]:
    wanted = bearers.canonical_resource(resource) if resource is not None else None
    found = [
        key_of(key_id, row)
        for (key_id,), row in view.prefix(SERVICE_ACCOUNT_KEYS)
        if row.get("tenant_key") == tenant_key and (wanted is None or row.get("resource") == wanted)
    ]
    return sorted(found, key=lambda key: (key.service_account, key.created_at or "", key.id))


def revoke_in(txn: WriteView, tenant_key: str, key_id: str) -> ServiceAccountKey | None:
    row = txn.get(SERVICE_ACCOUNT_KEYS, (key_id,))
    if row is None or row.get("tenant_key") != tenant_key:
        return None
    txn.delete(SERVICE_ACCOUNT_KEYS, (key_id,))
    return key_of(key_id, row)


class ServiceAccountKeyStore:
    """The :class:`~rb2.core.identity.ServiceAccountKeys` half of
    :class:`~rb2.auth.identity.LinkedIdentityDirectory`, which inherits it — one object, because the
    account a key names is kept by the same tables."""

    _db: Database

    async def mint_key(
        self,
        *,
        tenant_key: str,
        service_account: str,
        label: str,
        resource: str,
        by: str,
        roles: Sequence[str] = (),
        origin_source: str | None = None,
    ) -> tuple[ServiceAccountKey, str]:
        wanted = list(roles)
        minted = await self._db.awrite(
            lambda txn: mint_in(
                txn,
                tenant_key=tenant_key,
                service_account=service_account,
                label=label,
                resource=resource,
                by=by,
                roles=wanted,
                origin_source=origin_source,
            ),
            AUTH.module_id,
        )
        logger.info("Service account key %s minted for %s by %s", minted[0].id, minted[0].service_account, by)
        return minted

    async def keys(self, tenant_key: str, resource: str | None = None) -> list[ServiceAccountKey]:
        return await self._db.aread(lambda view: keys_in(view, tenant_key, resource))

    async def revoke_key(self, *, tenant_key: str, key_id: str, by: str) -> ServiceAccountKey | None:
        revoked = await self._db.awrite(lambda txn: revoke_in(txn, tenant_key, key_id), AUTH.module_id)
        if revoked is not None:
            logger.info("Service account key %s of %s revoked by %s", key_id, revoked.service_account, by)
        return revoked


def bearer_of(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header or not header.lower().startswith(_BEARER_PREFIX):
        return None
    return header[len(_BEARER_PREFIX) :].strip()


class ServiceAccountKeyProvider:
    """``Authorization: Bearer ragbits_sk_…`` — a service account key (ADR 0266).

    Answers only for its own prefix, so an embed token still reaches its provider; a key of this kind
    that is malformed, unknown, revoked, presented outside its resource, or naming an account that is
    no longer a service account is :class:`Rejected` — never passed on to a weaker credential.
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        bearer = bearer_of(request)
        if bearer is None or not bearer.startswith(bearers.KEY_PREFIX):
            return Absent()
        parsed = bearers.parse(bearer, bearers.KEY_PREFIX)
        if parsed is None:
            return Rejected("Invalid service account key")
        key_id, secret = parsed
        db = database(request)
        found = await db.aread(lambda view: _key_and_account_in(view, key_id))
        if found is None:
            return Rejected("Invalid service account key")
        row, account = found
        if not bearers.matches(secret, row.get("digest")):
            return Rejected("Invalid service account key")
        if not bearers.under_resource(request.url.path, str(row.get("resource") or "")):
            return Rejected("This key is not for this endpoint", status_code=403)
        if account is None or account_kind(account) != SERVICE_ACCOUNT_KIND:
            return Rejected("Invalid service account key")
        await _touch(db, key_id, row)
        from .identity import _with_project_access

        return await _with_project_access(
            request,
            Principal(
                user_id=str(row["user_id"]),
                tenant_key=str(account.get("tenant_key") or row.get("tenant_key")),
                groups=[],
                kind=SERVICE_ACCOUNT,
            ),
        )


def _key_and_account_in(view: ReadView, key_id: str) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    row = view.get(SERVICE_ACCOUNT_KEYS, (key_id,))
    if row is None:
        return None
    return row, view.get(USERS, (row.get("user_id"),))


async def _touch(db: Database, key_id: str, row: dict[str, Any]) -> None:
    """Record that the key was used, at most once a minute; a failure here never fails the request."""
    now = now_utc()
    last = row.get("last_used_at")
    if isinstance(last, datetime) and now - last < _LAST_USED_RESOLUTION:
        return

    def write(txn: WriteView) -> None:
        current = txn.get(SERVICE_ACCOUNT_KEYS, (key_id,))
        if current is not None:
            current["last_used_at"] = now
            txn.put(SERVICE_ACCOUNT_KEYS, (key_id,), current)

    try:
        await db.awrite(write, AUTH.module_id)
    except Exception:
        logger.warning("Could not record the use of service account key %s", key_id, exc_info=True)
