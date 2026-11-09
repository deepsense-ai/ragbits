"""redb store for connection grants and their step-up CSRF states.

Generalized from the Google-only version: a grant's key is ``scope_key`` (a user id or a tenant key,
depending on the resolver — see ``base.CredentialResolver.scope_key_for``), and its payload is one
opaque ``credential_data`` blob whose shape only the resolver that wrote it understands. The store
itself never interprets that shape: it takes the app's one embedded :class:`rb2.db.Database`, and
every public coroutine runs its body inside one transaction on a worker thread
(``Database.awrite``/``aread``).

``credential_data`` is encrypted at rest with ``RAGBITS_CONNECTION_ENCRYPTION_KEY`` (a Fernet key) when
one is configured — resolvers and callers never see this, they always deal in plain ``dict``s; only
``_encode``/``_decode`` below know the stored string is ``"plain:" + json`` or ``"enc:" + <token>``.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView

from .base import ConnectionGrant
from .config import connection_encryption_key

logger = logging.getLogger(__name__)

#: The extension id — durable, spelled once and owned here (ADR 0020); the entry point,
#: ``Extension.id`` and the storage module handle all read it from here. The web channel spells the
#: same string as ``CONNECTIONS_FEATURE_KEY``, the ``features`` slot it mirrors the catalog from — a
#: slot core names, not this extension's identity.
EXTENSION_ID = "connections"
CONNECTIONS_MODULE = ModuleHandle(EXTENSION_ID)

# -> {credential_data, tenant_id, expires_at, created_at, updated_at}
# Deliberately NOT keyed by session id: a connection's grant must outlive any single browser
# session — scope_key is the durable identity. `credential_data` is the opaque encoded string
# (see `_encode`); `expires_at` is nullable — None means "never expires / not applicable," a
# value in the past means "refresh before use," not "row is garbage" (grants are never
# TTL-swept; only the CSRF states below are).
# Replicates (ADR 0031) — a grant must survive a cohort move; encryption at rest of the
# replicated copy is #256. `tenant_id` is not part of the key (the key is the resolver's, opaque to
# this store) but is recorded in the value so a tenant erase can reach the row on the aggregate,
# which resolves a row's scope from its own `tenant`/`tenant_id` field; it is None for a grant
# written by a caller that has no tenant.
GRANTS = CONNECTIONS_MODULE.table("grants", key=("scope_key", "connection_id"))
# -> {scope_key, connection_id, connection_ids, tenant_id, return_to, expires_at}
# Short-lived CSRF state for a connection's step-up authorize/callback round trip. The flow is
# initiated by an *already-authenticated* caller, so the state binds scope_key, the connection(s)
# and the caller's tenant at mint time; the callback then trusts the state row for who and what —
# never a client-supplied query param. `connection_ids` is the whole list a merged consent was
# minted for (`BundleConnectable`); `connection_id` stays its first entry so a row reads the same
# way whichever flow wrote it. The tenant is on the row for the same reason as the rest: the
# callback route has no principal, and the grant it writes has to name its scope (ADR 0033).
# Consumed exactly once (`consume_oauth_state` deletes on read), otherwise expired after
# `_STATE_TTL_MINUTES` and swept by `cleanup_expired`. A single-use nonce,
# consumed by the instance that minted it — so it never replicates.
OAUTH_STATES = CONNECTIONS_MODULE.table("oauth_states", key=("state",), replicate=False)
# -> {ok, connection_id, reason, origin, return_to, expires_at}
# A callback's outcome, waiting for the app's result page to read it (ADR 0224). The reason can
# name an email address, so it travels under a random id rather than in the popup's URL. Readable
# until it expires after `_RESULT_TTL_MINUTES`, then swept with the states. Holds no tenant: it
# is gone before an erase could matter. Read by the instance that wrote it.
POPUP_RESULTS = CONNECTIONS_MODULE.table("popup_results", key=("result_id",), replicate=False)
# -> {epoch, tenant_id, updated_at}
# The authorization generation of one (scope_key, connection_id) (ADR 0202): bumped, in the same
# transaction, by every revocation — a Disconnect, an operator unbinding a service account, a service account disabled.
# A state row records the generation it was minted at and a callback may write its grant only while
# that is still current, so a consent begun before a revocation cannot finish after it. A grant row
# records the generation it was written at, and a refresh may only update the row it read — so a
# refresh in flight across a revocation (and a re-grant) cannot resurrect the old credential.
# Missing means generation 0. Replicates under the tenant, like the grants it fences.
EPOCHS = CONNECTIONS_MODULE.table("epochs", key=("scope_key", "connection_id"))
# -> {bound_by, bound_at}
# A shared service account's deliberate use of a connection whose credential is not per account — a
# tenant-wide OAuth grant, a static project key (ADR 0202). Keyed by the service account's own account, never
# by the resolver's scope key: that key is the tenant's for these credentials, and every service account of the
# tenant would share one row. Unbinding deletes this row and never the shared credential behind it.
SERVICE_ACCOUNT_BINDINGS = CONNECTIONS_MODULE.table(
    "service_account_bindings", key=("tenant_id", "account_id", "connection_id")
)
# -> {event, by, at, tenant_id}
# The last operator decision about one connection of one place (ADR 0210): ``consent_started``,
# ``consent_cancelled``, ``bound`` (a shared credential), ``revoked`` (its own grant) or ``unbound``
# (a shared binding) — what tells a connection revoked since from one never bound, and who did it.
# Written in the very transaction that makes the change, so a later decision can never be overwritten
# by an earlier one finishing last. Evidence for the console only; nothing decides access from it.
SERVICE_ACCOUNT_EVENTS = CONNECTIONS_MODULE.table(
    "service_account_events", key=("tenant_id", "account_id", "connection_id")
)
# -> {outcome, error, at, fence, tenant_id}
# What a service account's turn last observed through one connection (ADR 0210), by ``kind``: ``credential`` —
# its credential ``resolved`` or was ``unresolved`` (a refresh refused, a key gone) — and ``call`` —
# its last tool call ``answered`` or ``raised`` (``error`` is the exception's type, never its
# message). Neither is the provider's health: a tool may fail before reaching the provider, or answer
# with an error value. ``fence`` is the authorization generations read before the turn resolved the
# credential; the row is written only while they are current and read only while they still are, so
# a result from before an unbind, a rebind or a reconnect says nothing about the credential after it.
SERVICE_ACCOUNT_RESULTS = CONNECTIONS_MODULE.table(
    "service_account_results", key=("tenant_id", "account_id", "connection_id", "kind")
)


def _upgrade(view: WriteView, from_version: int) -> None:
    """v1 → v2: drop every grant, because v1's keys cannot be translated into v2's.

    v1 keyed a user-scoped grant on the bare ``user_id``; v2 keys it on ``(tenant, user_id)``
    (:meth:`OAuth2Resolver.scope_key_for`) because a bare ``user_id`` is host-supplied on the embed
    path and therefore collides across tenants. Re-keying an existing row would require knowing
    which tenant it belonged to — and the row records only the ``scope_key``, so that information
    does not exist. It is not a hard migration, it is an undefined one, and the rows it would have
    to guess at are precisely the ambiguous ones the change exists to eliminate.

    Deleting rather than orphaning: left in place they are unreachable under the v2 key *and* they
    still hold live credential material that nothing can read, refresh or revoke. A token nobody can
    reach is not harmless, it is untracked. Every user reconnects once, which works cleanly because
    ``begin_authorize`` forces fresh consent whenever a grant cannot be resolved.
    """
    dropped = 0
    for key, _ in view.prefix(GRANTS):
        view.delete(GRANTS, key)
        dropped += 1
    logger.warning(
        "connections schema v%d → v2: deleted %d connection grant(s). v1 keyed a per-user grant on "
        "the bare user_id, which is host-supplied for embed tokens and so collides across tenants; "
        "v2 keys it on (tenant, user_id) and the old rows cannot be attributed to a tenant. Every "
        "user must reconnect once — the Connect button forces fresh consent.",
        from_version,
        dropped,
    )


SCHEMA = Schema(
    version=2,
    tables=[
        GRANTS,
        OAUTH_STATES,
        POPUP_RESULTS,
        EPOCHS,
        SERVICE_ACCOUNT_BINDINGS,
        SERVICE_ACCOUNT_EVENTS,
        SERVICE_ACCOUNT_RESULTS,
    ],
    upgrade=_upgrade,
)

#: A repeated outcome is written again only after this long, so a busy service_account does not write per call.
RESULT_REFRESH = timedelta(minutes=5)


class GrantRevoked(Exception):
    """A grant write that a revocation overtook (ADR 0202): a consent minted before the connection
    was disconnected or unbound, or a refresh of a grant that was revoked — and perhaps granted again —
    while it ran. Nothing is written. Raised to the writer; the callback route shows it to the person."""


#: The shape every CSRF ``state`` must have (what ``secrets.token_urlsafe`` mints): checked when one is
#: saved, so a resolver minting another fails at authorize, and the callback looks up nothing else.
STATE_SHAPE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_STATE_TTL_MINUTES = 10  # matches AuthSessionStore's login-state TTL
_RESULT_TTL_MINUTES = 5  # the result page reads it the moment the popup lands there

_PLAIN_PREFIX = "plain:"
_ENC_PREFIX = "enc:"
_warned_plaintext = False  # module-level: the "storing plaintext" warning fires once per process


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ServiceAccountEvent:
    """Who made an operator's change to a service account's connection, for its event row (ADR 0210)."""

    account_id: str
    by: str | None


def _pending_in(view: ReadView, scope_key: str, connection_id: str, now: datetime) -> datetime | None:
    pending = [
        row["expires_at"]
        for _key, row in view.prefix(OAUTH_STATES)
        if row.get("scope_key") == scope_key
        and connection_id in (row.get("connection_ids") or [row.get("connection_id")])
        and row["expires_at"] > now
    ]
    return max(pending) if pending else None


def _current_in(view: ReadView, fence: Sequence[Sequence[Any]]) -> bool:
    """Whether every entry of a service account observation's fence still holds (ADR 0210)."""

    def holds(entry: Sequence[Any]) -> bool:
        if len(entry) != 4:
            return False
        kind, a, b, n = entry
        if kind == "generation":
            return _generation_in(view, str(a), str(b)) == int(n)
        if kind == "revision":
            row = view.get(GRANTS, (str(a), str(b)))
            return (_revision_of(row) if row is not None else 0) == int(n)
        return False

    return bool(fence) and all(holds(entry) for entry in fence)


def _revision_of(row: dict | None) -> int:
    """Which credential a grant row is; rows from before revisions are revision 1."""
    return int(row.get("revision", 1)) if row is not None else 0


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` for a service account's connection evidence and bindings — every
    table here keyed by tenant first (ADR 0210). Grants, keyed by the resolver's opaque key, are not
    reached by a prefix and are left to their own erase, as before."""
    return {
        table.name: view.delete_prefix(table, tenant_id)
        for table in (SERVICE_ACCOUNT_BINDINGS, SERVICE_ACCOUNT_EVENTS, SERVICE_ACCOUNT_RESULTS)
    }


def _generation_in(view: ReadView, scope_key: str, connection_id: str) -> int:
    row = view.get(EPOCHS, (scope_key, connection_id))
    return int(row["epoch"]) if row is not None else 0


def _encode(credential_data: dict[str, Any]) -> str:
    """``dict`` -> the stored string, encrypted if a key is configured."""
    global _warned_plaintext
    plain = json.dumps(credential_data)
    key = connection_encryption_key()
    if key is None:
        if not _warned_plaintext:
            logger.warning(
                "RAGBITS_CONNECTION_ENCRYPTION_KEY is not set — connection credentials (OAuth "
                "tokens, API keys) are stored in plaintext. Do not run like this in production."
            )
            _warned_plaintext = True
        return _PLAIN_PREFIX + plain
    return _ENC_PREFIX + Fernet(key).encrypt(plain.encode("utf-8")).decode("ascii")


def _decode(value: str) -> dict[str, Any]:
    """The stored string -> ``dict``, decrypting first if it was encrypted."""
    if value.startswith(_PLAIN_PREFIX):
        return json.loads(value[len(_PLAIN_PREFIX) :])
    if value.startswith(_ENC_PREFIX):
        key = connection_encryption_key()
        if key is None:
            raise RuntimeError(
                "Stored connection credential is encrypted, but RAGBITS_CONNECTION_ENCRYPTION_KEY "
                "is not set — was the key removed/rotated without re-encrypting existing grants?"
            )
        try:
            plain = Fernet(key).decrypt(value[len(_ENC_PREFIX) :].encode("ascii"))
        except InvalidToken as exc:
            raise RuntimeError(
                "Stored connection credential could not be decrypted with the configured "
                "RAGBITS_CONNECTION_ENCRYPTION_KEY — wrong or rotated key?"
            ) from exc
        return json.loads(plain)
    raise ValueError(f"unrecognized credential_data encoding (expected {_PLAIN_PREFIX!r} or {_ENC_PREFIX!r} prefix)")


@dataclass(frozen=True)
class PendingAuthorization:
    """What one single-use OAuth2 ``state`` row was minted for — the callback's only source of
    truth about who the round trip belongs to (it has no principal of its own)."""

    scope_key: str
    connection_id: str
    tenant_id: str | None
    return_to: str | None
    #: Every connection the round trip was minted for — ``(connection_id,)`` for an ordinary
    #: Connect, the whole group for a merged consent. Always non-empty and always led by
    #: ``connection_id``, so a caller that only knows the singular field is never lied to.
    connection_ids: tuple[str, ...] = ()
    #: The authorization generation of each connection when the state was minted (ADR 0202) — the
    #: callback's grant write is fenced on it. Empty on a row minted before generations existed.
    epochs: dict[str, int] | None = None

    def fence(self) -> dict[tuple[str, str], int]:
        """The ``(scope_key, connection_id) → generation`` fence a callback's store writes under —
        generation 0 for a row that predates generations, which a revocation since has bumped."""
        epochs = self.epochs or {}
        return {(self.scope_key, cid): int(epochs.get(cid, 0)) for cid in self.connection_ids}

    def __post_init__(self) -> None:
        if not self.connection_ids:
            object.__setattr__(self, "connection_ids", (self.connection_id,))


@dataclass(frozen=True)
class PopupResult:
    """One callback's outcome as the app's result page reads it (ADR 0224). ``origin`` is the
    opener's, already checked against the allowed origins, or ``None`` when none is known."""

    ok: bool
    connection_id: str | None
    reason: str | None
    origin: str | None
    #: The page the consent started from, checked at authorize time (ADR 0225).
    return_to: str | None = None


class ConnectionGrantStore:
    """The grant table's async surface, bound to the tenant whose grants it is about to touch.

    ``tenant_id`` is the scope every write names (ADR 0033): the key is the resolver's opaque
    ``scope_key``, so neither the change journal nor the aggregate can read a tenant off a grant
    row — the writer has to say it. It is recorded twice, and both copies are needed: on the
    envelope, so a tenant erase drops the grant's queued rows and its tombstone is filed under the
    right tenant; and in the row value, because the aggregate's erase matches a row by the row's
    own ``tenant``/``tenant_id`` field, not by the envelope's.

    ``None`` is the declared exception (#220 C12), not an oversight: a caller that genuinely has
    no tenant. Every route and the turn path have one — ``Principal.tenant_key`` is a ``str``, and
    an embed token falls back to its ``user_id`` for it — so the tenant-less store is what reads
    the state row in the callback (before the row says which tenant it is) and what sweeps expired
    CSRF states, neither of which writes a grant. A grant written through one stays outside every
    tenant erase; that is the ruled behaviour, not a hole to close by guessing.

    (C12 words the exception as "a ``scope_key`` that is a bare user id, for the embed case". That
    was schema v1. ``_upgrade`` deleted those rows precisely because a bare user id collides across
    tenants on the embed path, and :meth:`OAuth2Resolver.scope_key_for` has been tenant-qualified
    ever since.)
    """

    def __init__(
        self,
        db: Database,
        *,
        tenant_id: str | None = None,
        fence: dict[tuple[str, str], int] | None = None,
        refresh_only: bool = False,
    ) -> None:
        """``fence`` and ``refresh_only`` are the two writers a revocation must overtake (ADR 0202).
        A **fenced** store is a callback's: it writes a grant only while each fenced
        ``(scope_key, connection_id)`` is still at the generation its state was minted at. A
        **refresh-only** store is a turn's or a listing's: it never creates a grant, and it updates
        one only while the row is the very generation it read — so a refresh cannot bring back what was
        revoked while it ran. Either refusal is :class:`GrantRevoked`, and nothing is written."""
        self.db = db
        self.tenant_id = tenant_id
        self._fence = dict(fence or {})
        self._refresh_only = refresh_only
        #: ``(generation, revision)`` of each grant this store read — what a refresh-only write
        #: must still find (ADR 0202, ADR 0210).
        self._read: dict[tuple[str, str], tuple[int, int]] = {}

    # --- grant CRUD -------------------------------------------------------------------------

    async def get_grant(self, scope_key: str, connection_id: str) -> ConnectionGrant | None:
        found = await self.db.aread(lambda view: self._read_grant_in(view, scope_key, connection_id))
        if found is None:
            self._read.pop((scope_key, connection_id), None)
            return None
        grant, generation, revision = found
        self._read[(scope_key, connection_id)] = (generation, revision)
        return grant

    async def list_grants(self, scope_key: str) -> list[ConnectionGrant]:
        """Every grant held for one scope.

        Raises on an empty ``scope_key`` rather than answering: this is a **prefix** scan, so an
        empty key matches every grant in the table — every user's, across every connection. Answering
        "here they all are" to a caller that failed to identify anyone is the one outcome this must
        never have, and returning ``[]`` would hide the caller's bug instead of naming it.

        (An empty scope reaches the request path only via an embed token minted with ``user_id=""`` —
        refused there by ``router._scope_key``; this is the same rule for ragbits's own callers.)
        """
        if not scope_key:
            raise ValueError("list_grants needs a real scope_key: an empty one prefix-matches every grant in the table")
        return await self.db.aread(lambda view: self._list_grants_in(view, scope_key))

    async def upsert_grant(
        self,
        *,
        scope_key: str,
        connection_id: str,
        credential_data: dict[str, Any],
        expires_at: datetime | None,
    ) -> None:
        await self.db.awrite(
            lambda txn: self._upsert_grant_in(txn, scope_key, connection_id, credential_data, expires_at),
            GRANTS.module_id,
            replicate=Context(self.tenant_id),
        )

    async def delete_grant(
        self, scope_key: str, connection_id: str, *, service_account: ServiceAccountEvent | None = None
    ) -> bool:
        """Revoke: delete the grant, bump its authorization generation and drop every consent still
        pending for it, in one transaction (ADR 0202). Neither a consent minted before this nor a
        refresh running across it can write the credential back. ``service_account`` records the operator's
        ``revoked`` in the same transaction, when a grant was there (ADR 0210)."""

        def body(txn: WriteView) -> bool:
            deleted = self._revoke_in(txn, scope_key, connection_id)
            if deleted and service_account is not None:
                self._event_in(txn, service_account, connection_id, "revoked")
            return deleted

        return await self.db.awrite(body, GRANTS.module_id, replicate=Context(self.tenant_id))

    async def cancel_pending(self, scope_key: str, connection_id: str, *, service_account: ServiceAccountEvent) -> bool:
        """An operator's cancel of a service account's pending consent (ADR 0210): what :meth:`revoke_pending`
        does — every pending state dropped, the generation bumped, the grant kept — and the
        ``consent_cancelled`` event, in one transaction. Whether a consent was pending."""
        now = _now()

        def body(txn: WriteView) -> bool:
            pending = _pending_in(txn, scope_key, connection_id, now) is not None
            self._suspend_in(txn, scope_key, connection_id)
            if pending:
                self._event_in(txn, service_account, connection_id, "consent_cancelled")
            return pending

        return await self.db.awrite(body, GRANTS.module_id, replicate=Context(self.tenant_id))

    async def revoke_pending(self, scope_key: str, connection_id: str) -> None:
        """Invalidate every consent pending for ``(scope_key, connection_id)`` and fence off refreshes
        in flight, keeping the grant itself — what disabling a service account does: it comes back as it was, and
        nothing begun before it was disabled completes. The kept row is retagged with the new
        generation in the same transaction, so a refresh that read it before is refused and one that
        reads it afterwards — once the service account is enabled again — succeeds."""
        await self.db.awrite(
            lambda txn: self._suspend_in(txn, scope_key, connection_id),
            GRANTS.module_id,
            replicate=Context(self.tenant_id),
        )

    async def generation(self, scope_key: str, connection_id: str) -> int:
        return await self.db.aread(lambda view: _generation_in(view, scope_key, connection_id))

    # --- a service account's binding of a shared credential (ADR 0202) -------------------------------------

    async def bind_shared(self, account_id: str, connection_id: str, *, by: str, choice: str | None = None) -> None:
        """Write the service account's binding of a shared credential — fenced like a consent's state: a store
        built with the service account's and the binding's generations (read before anything was checked)
        refuses to land it once either has moved — and its ``bound`` event, in the same transaction."""
        key = (self._service_account_tenant(), account_id, connection_id)

        def body(txn: WriteView) -> None:
            self._check_fence_in(txn)
            existing = txn.get(SERVICE_ACCOUNT_BINDINGS, key)
            if existing is not None and existing.get("choice") != choice:
                # Another named credential than the one bound (ADR 0211): a switch, fenced like an
                # unbind, so nothing observed of the old credential is read about the new one.
                self._bump_in(txn, *self.binding_fence_key(account_id, connection_id))
            txn.put(SERVICE_ACCOUNT_BINDINGS, key, {"bound_by": by, "bound_at": _now(), "choice": choice})
            self._event_in(txn, ServiceAccountEvent(account_id, by), connection_id, "bound", choice=choice)

        await self.db.awrite(body, SERVICE_ACCOUNT_BINDINGS.module_id, replicate=Context(self.tenant_id))

    async def service_account_generation(self, account_id: str) -> int:
        """The generation of a service account as a whole — bumped when it is disabled
        (:meth:`suspend_service_account`)."""
        return await self.generation(*self.service_account_fence_key(account_id))

    async def suspend_service_account(self, account_id: str) -> None:
        """Bump the service account's own generation: a binding begun before the service account was disabled, fenced on
        it, is refused when it tries to land."""
        await self.revoke_pending(*self.service_account_fence_key(account_id))

    def service_account_fence_key(self, account_id: str) -> tuple[str, str]:
        return (
            f"service_account:{len(self._service_account_tenant())}:{self._service_account_tenant()}:{account_id}",
            "*",
        )

    async def unbind_shared(self, account_id: str, connection_id: str, *, by: str | None = None) -> bool:
        """Delete the service account's binding and bump the binding's own generation in one transaction, so a
        bind that read the old one cannot land after this — with the ``unbound`` event, when there
        was a binding."""
        key = (self._service_account_tenant(), account_id, connection_id)
        generation_key = self.binding_fence_key(account_id, connection_id)

        def body(txn: WriteView) -> bool:
            deleted = bool(txn.delete(SERVICE_ACCOUNT_BINDINGS, key))
            self._bump_in(txn, *generation_key)
            if deleted:
                self._event_in(txn, ServiceAccountEvent(account_id, by), connection_id, "unbound")
            return deleted

        return await self.db.awrite(body, SERVICE_ACCOUNT_BINDINGS.module_id, replicate=Context(self.tenant_id))

    def binding_fence_key(self, account_id: str, connection_id: str) -> tuple[str, str]:
        """The generation of one place's binding of one shared connection."""
        return (self.service_account_fence_key(account_id)[0], connection_id)

    async def shared_binding(self, account_id: str, connection_id: str) -> dict | None:
        key = (self._service_account_tenant(), account_id, connection_id)
        return await self.db.aread(lambda view: view.get(SERVICE_ACCOUNT_BINDINGS, key))

    # --- what the console says about a service account's connection (ADR 0210) -----------------------------

    async def pending_consent(self, scope_key: str, connection_id: str) -> datetime | None:
        """When the latest unexpired consent begun for ``(scope_key, connection_id)`` expires — a
        consent an operator started and has not finished — or ``None``."""
        now = _now()
        return await self.db.aread(lambda view: _pending_in(view, scope_key, connection_id, now))

    async def service_account_event(self, account_id: str, connection_id: str) -> dict | None:
        key = (self._service_account_tenant(), account_id, connection_id)
        return await self.db.aread(lambda view: view.get(SERVICE_ACCOUNT_EVENTS, key))

    async def generations(
        self, keys: Sequence[tuple[str, str]], *, grants: Sequence[tuple[str, str]] = ()
    ) -> list[list[Any]]:
        """The fence a service account's turn observes a connection under, read in one snapshot:
        ``["generation", scope_key, connection_id, n]`` for each of ``keys``, and
        ``["revision", scope_key, connection_id, n]`` for each grant in ``grants`` (0 when absent) —
        so a credential replaced by a new consent, without a revocation, moves the fence too."""

        def body(view: ReadView) -> list[list[Any]]:
            fence: list[list[Any]] = [["generation", a, b, _generation_in(view, a, b)] for a, b in keys]
            for a, b in grants:
                row = view.get(GRANTS, (a, b))
                fence.append(["revision", a, b, _revision_of(row) if row is not None else 0])
            return fence

        return await self.db.aread(body)

    async def observe_service_account_result(  # noqa: PLR0913 — one observation, field by field
        self,
        account_id: str,
        connection_id: str,
        *,
        kind: str,
        outcome: str,
        error: str | None,
        fence: list[list[Any]],
    ) -> bool:
        """Record what a service account's turn observed — only while every generation in ``fence`` is still
        current (a result from before an unbind, rebind or reconnect lands nothing), and skipped when
        it repeats the stored one and that one is recent. Whether it was written."""
        key = (self._service_account_tenant(), account_id, connection_id, kind)
        now = _now()

        def body(txn: WriteView) -> bool:
            if not _current_in(txn, fence):
                return False
            current = txn.get(SERVICE_ACCOUNT_RESULTS, key)
            if (
                current is not None
                and (current.get("outcome"), current.get("error"), current.get("fence")) == (outcome, error, fence)
                and current["at"] > now - RESULT_REFRESH
            ):
                return False
            row = {"outcome": outcome, "error": error, "at": now, "fence": fence, "tenant_id": self.tenant_id}
            txn.put(SERVICE_ACCOUNT_RESULTS, key, row)
            return True

        return await self.db.awrite(body, SERVICE_ACCOUNT_RESULTS.module_id, replicate=Context(self.tenant_id))

    async def service_account_result(self, account_id: str, connection_id: str, kind: str) -> dict | None:
        """The last observation of ``kind`` — ``None`` when there is none, or when its fence moved
        since (it was about a credential that is no longer the one bound)."""
        key = (self._service_account_tenant(), account_id, connection_id, kind)

        def body(view: ReadView) -> dict | None:
            row = view.get(SERVICE_ACCOUNT_RESULTS, key)
            return row if row is not None and _current_in(view, row.get("fence") or []) else None

        return await self.db.aread(body)

    def _event_in(
        self,
        txn: WriteView,
        service_account: ServiceAccountEvent,
        connection_id: str,
        event: str,
        *,
        choice: str | None = None,
    ) -> None:
        row = {"event": event, "by": service_account.by, "at": _now(), "tenant_id": self.tenant_id}
        if choice is not None:
            row["choice"] = choice
        txn.put(
            SERVICE_ACCOUNT_EVENTS, (self._service_account_tenant(), service_account.account_id, connection_id), row
        )

    def _service_account_tenant(self) -> str:
        if not self.tenant_id:
            raise ValueError("a service account's binding is kept under its tenant; this store has none")
        return self.tenant_id

    # --- OAuth2 pending states — stored in the database so they survive a restart -------------

    async def save_oauth_state(
        self,
        state: str,
        *,
        scope_key: str,
        connection_id: str,
        return_to: str | None,
        connection_ids: Sequence[str] | None = None,
        service_account: ServiceAccountEvent | None = None,
    ) -> None:
        """Mint the single-use CSRF state, carrying this store's tenant to the callback — and, for a
        service account's consent an operator began, its ``consent_started`` event in the same transaction.

        ``connection_ids`` names every connection a merged consent covers; it must be led by
        ``connection_id``, so the row's two fields can never disagree about what the round trip is for.
        """
        if not STATE_SHAPE.fullmatch(state):
            raise ValueError(f"an OAuth state must match {STATE_SHAPE.pattern}")
        ids = list(connection_ids) if connection_ids else [connection_id]
        if ids[0] != connection_id:
            raise ValueError("connection_ids must start with connection_id")

        def body(txn: WriteView) -> None:
            # A fenced store mints only while every generation it read before the provider's
            # authorize URL was built is still current: a revocation that landed in between —
            # an unbind, a service account disabled — refuses the state rather than minting one at the new
            # generation, which would let a consent begun before the revocation finish after it.
            self._check_fence_in(txn)
            # The generation is read in the transaction that mints the state, so a revocation is
            # either before this (and the state carries the new generation) or after (and fences it).
            txn.put(
                OAUTH_STATES,
                (state,),
                {
                    "scope_key": scope_key,
                    "connection_id": connection_id,
                    "connection_ids": ids,
                    "tenant_id": self.tenant_id,
                    "return_to": return_to,
                    "expires_at": _now() + timedelta(minutes=_STATE_TTL_MINUTES),
                    "epochs": {cid: _generation_in(txn, scope_key, cid) for cid in ids},
                },
            )
            if service_account is not None:
                self._event_in(txn, service_account, connection_id, "consent_started")

        await self.db.awrite(
            body, OAUTH_STATES.module_id, replicate=Context(self.tenant_id) if service_account is not None else True
        )

    async def consume_oauth_state(self, state: str) -> PendingAuthorization | None:
        """What a valid, unconsumed ``state`` was minted for, else ``None``. Delete-on-read: a
        state is single-use, exactly like the login flow's — the get and the delete share one write
        transaction (the old ``DELETE .. RETURNING``)."""
        return await self.db.awrite(lambda txn: self._consume_oauth_state_in(txn, state), OAUTH_STATES.module_id)

    async def save_popup_result(
        self,
        *,
        ok: bool,
        connection_id: str | None,
        reason: str | None,
        origin: str | None,
        return_to: str | None = None,
    ) -> str:
        """Keep a callback's outcome for the app's result page and return the one-time id it is
        read back under (ADR 0224)."""
        result_id = secrets.token_urlsafe(32)
        row = {
            "ok": ok,
            "connection_id": connection_id,
            "reason": reason,
            "origin": origin,
            "return_to": return_to,
            "expires_at": _now() + timedelta(minutes=_RESULT_TTL_MINUTES),
        }
        await self.db.awrite(lambda txn: txn.put(POPUP_RESULTS, (result_id,), row), POPUP_RESULTS.module_id)
        return result_id

    async def read_popup_result(self, result_id: str) -> PopupResult | None:
        """The outcome kept under ``result_id`` until it expires, else ``None``. Not deleted on read:
        the page may read it twice (a reload, a remount), and the sweep removes it."""
        return await self.db.aread(lambda view: self._read_popup_result_in(view, result_id))

    async def cleanup_expired(self) -> None:
        """Sweep expired CSRF states and unread popup results. Grants are intentionally never swept
        — ``expires_at`` means "refresh before use," not "row is garbage"."""
        await self.db.awrite(self._cleanup_expired_in, OAUTH_STATES.module_id)

    # --- transaction bodies (run on a worker thread inside one transaction) --------------------

    def _get_grant_in(self, view: ReadView, scope_key: str, connection_id: str) -> ConnectionGrant | None:
        row = view.get(GRANTS, (scope_key, connection_id))
        return None if row is None else self._row_to_grant(scope_key, connection_id, row)

    def _read_grant_in(
        self, view: ReadView, scope_key: str, connection_id: str
    ) -> tuple[ConnectionGrant, int, int] | None:
        row = view.get(GRANTS, (scope_key, connection_id))
        if row is None:
            return None
        return self._row_to_grant(scope_key, connection_id, row), int(row.get("epoch", 0)), _revision_of(row)

    def _check_fence_in(self, view: ReadView) -> None:
        stale = [key for key, generation in self._fence.items() if _generation_in(view, *key) != generation]
        if stale:
            raise GrantRevoked(
                "This connection was disconnected, unbound or its service account disabled while the consent was "
                "under way, "
                "so it was not kept. Connect again if it should be."
            )

    def _suspend_in(self, txn: WriteView, scope_key: str, connection_id: str) -> None:
        self._bump_in(txn, scope_key, connection_id)
        row = txn.get(GRANTS, (scope_key, connection_id))
        if row is not None:
            row["epoch"] = _generation_in(txn, scope_key, connection_id)
            txn.put(GRANTS, (scope_key, connection_id), row)

    def _revoke_in(self, txn: WriteView, scope_key: str, connection_id: str) -> bool:
        deleted = txn.delete(GRANTS, (scope_key, connection_id))
        self._bump_in(txn, scope_key, connection_id)
        return bool(deleted)

    def _bump_in(self, txn: WriteView, scope_key: str, connection_id: str) -> None:
        txn.put(
            EPOCHS,
            (scope_key, connection_id),
            {
                "epoch": _generation_in(txn, scope_key, connection_id) + 1,
                "tenant_id": self.tenant_id,
                "updated_at": _now(),
            },
        )
        # The pending consents go too: the generation already fences them, and a state row that can
        # only ever be refused is clutter — and a click on its link now says "expired" at once.
        for (state,), row in list(txn.prefix(OAUTH_STATES)):
            covered = row.get("connection_ids") or [row["connection_id"]]
            if row.get("scope_key") == scope_key and connection_id in covered:
                txn.delete(OAUTH_STATES, (state,))

    def _list_grants_in(self, view: ReadView, scope_key: str) -> list[ConnectionGrant]:
        return [
            self._row_to_grant(key[0], key[1], row)  # type: ignore[arg-type]
            for key, row in view.prefix(GRANTS, scope_key)
        ]

    def _upsert_grant_in(
        self,
        txn: WriteView,
        scope_key: str,
        connection_id: str,
        credential_data: dict[str, Any],
        expires_at: datetime | None,
    ) -> None:
        now = _now()
        existing = txn.get(GRANTS, (scope_key, connection_id))
        generation = _generation_in(txn, scope_key, connection_id)
        self._check_fence_in(txn)
        if self._refresh_only:
            # The row must still be the very generation this store read, and that must still be the
            # current one: a revocation since (row gone), a re-grant (row retagged by its callback) or
            # a suspension (row retagged by `revoke_pending`) each leave a stale refresh nothing to write.
            # The revision too: a new consent that replaced the credential while this refresh ran
            # (no revocation in between, so the generation did not move) is not overwritten by it.
            read = self._read.get((scope_key, connection_id))
            row_generation = int(existing.get("epoch", 0)) if existing is not None else None
            if (
                read is None
                or existing is None
                or row_generation != read[0]
                or generation != read[0]
                or _revision_of(existing) != read[1]
            ):
                raise GrantRevoked("the grant was revoked or replaced while it was being refreshed")
        # The tenant this grant belongs to, so an erase of that tenant reaches the row on the
        # aggregate too (which matches a row by the row's own field, never by the envelope's). A
        # store with no tenant keeps what is already recorded rather than blanking it: a refresh
        # from a tenant-less path must not quietly take a grant back out of every tenant erase.
        #
        # Rows written before this field do not have it, and this store cannot fill them in:
        # `scope_key` is the resolver's, and reading a tenant out of it means knowing its format,
        # which only the resolver does (`Connectable` is a Protocol — an app can bring its own).
        # Not that the tenant is unrecoverable — the in-tree `OAuth2Resolver` length-prefixes it
        # exactly so the split is unambiguous — but that recovering it is the resolver's job, not
        # the storage layer's. A backfill therefore belongs where the catalog is (the extension
        # lifespan), asking each connection's resolver. Until one exists such a row stays outside
        # a tenant erase, and the next write from a caller that knows a tenant repairs it.
        tenant_id = self.tenant_id if self.tenant_id is not None else (existing or {}).get("tenant_id")
        txn.put(
            GRANTS,
            (scope_key, connection_id),
            {
                "credential_data": _encode(credential_data),
                "expires_at": expires_at,
                "tenant_id": tenant_id,
                "created_at": existing["created_at"] if existing is not None else now,
                "updated_at": now,
                # The generation this credential belongs to: a refresh that read an older one, or a
                # row since revoked and granted again, does not overwrite it.
                "epoch": generation,
                # Which credential this is (ADR 0210): a refresh keeps it, any other write — a new
                # consent replacing the grant, with or without a revocation first — is a new one.
                "revision": _revision_of(existing)
                if self._refresh_only and existing is not None
                else (_revision_of(existing) + 1 if existing is not None else 1),
            },
        )

    @staticmethod
    def _consume_oauth_state_in(txn: WriteView, state: str) -> PendingAuthorization | None:
        row = txn.get(OAUTH_STATES, (state,))
        if row is None:
            return None
        txn.delete(OAUTH_STATES, (state,))
        if row["expires_at"] <= _now():
            return None  # expired: consumed (deleted) but not honored
        return PendingAuthorization(
            scope_key=row["scope_key"],
            connection_id=row["connection_id"],
            # Absent on a state row minted before the field existed (its TTL is 10 minutes, so
            # only across an upgrade): the callback then writes a tenant-less grant, exactly as
            # it did before.
            tenant_id=row.get("tenant_id"),
            return_to=row.get("return_to"),
            # Absent on a row minted before merged consents existed: one connection, the singular.
            connection_ids=tuple(row.get("connection_ids") or (row["connection_id"],)),
            epochs=dict(row.get("epochs") or {}),
        )

    @staticmethod
    def _cleanup_expired_in(txn: WriteView) -> None:
        now = _now()
        for table in (OAUTH_STATES, POPUP_RESULTS):
            for key, row in list(txn.prefix(table)):
                if row["expires_at"] <= now:
                    txn.delete(table, key)

    @staticmethod
    def _read_popup_result_in(view: ReadView, result_id: str) -> PopupResult | None:
        row = view.get(POPUP_RESULTS, (result_id,))
        if row is None or row["expires_at"] <= _now():
            return None
        return PopupResult(
            ok=row["ok"],
            connection_id=row["connection_id"],
            reason=row["reason"],
            origin=row["origin"],
            return_to=row.get("return_to"),
        )

    @staticmethod
    def _row_to_grant(scope_key: str, connection_id: str, row: dict) -> ConnectionGrant:
        return ConnectionGrant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data=_decode(row["credential_data"]),
            expires_at=row.get("expires_at"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
