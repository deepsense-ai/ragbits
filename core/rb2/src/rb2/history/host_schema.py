"""The host's own tables (ADR 0127 §0.7, §0.9, §9): runs, commits, revocations, revisions, salt.

The trusted application host is the only writer of these tables. They are **additive**: the
``host`` module namespace sits next to ``core`` and the extensions' namespaces, is created by the
same :func:`rb2.db.apply_schemas` boot step, and never touches a legacy business table or a
``core/*`` row. Every accessor is backend-neutral — one ordered-bytes interface over redb, SQLite
(``Database.open_sqlite``) and PostgreSQL (``Database.open_postgres``) — and comes in two forms
following this repo's storage rule: a ``*_in(txn, ...)`` body for a caller that already holds the
turn's write transaction, and a wrapper that opens its own short transaction (never call the
wrapper inside ``Database.awrite``).

What the tables record, and who consumes them:

* ``host/runs`` — one row per admitted run: the scope the host bound the run's
  :class:`~rb2.host.session.ConversationSession` to (project, tenant, principal, conversation,
  execution ``scope`` key, ``mode``, ``revision``, runtime ``generation``) and its lifecycle
  (``active`` → ``released``). T08's revalidation reads it on every operation; T16 fences replaced
  runtimes through ``generation``.
* ``host/commits`` — ``(run_id, commit_id)`` → ``digest``, ``status``, ``outcome``. The commit id is
  bound to the digest of the prepared record *and* to its admitted run: a repeated identical
  commit is answered from this row, a reused id with another digest is refused, a commit for a
  run the host never admitted is refused. The ``committed`` row is written in the same
  transaction as the turn (:func:`commit_once`), so an acknowledgement retry can never write twice.
* ``host/capability_revocations`` — ``run_id`` → why and when the run's capability stopped being
  honoured (release, erasure, replaced generation, operator). Revalidation refuses a revoked run
  before reading anything; erasure of a conversation revokes its live runs so a late write cannot
  resurrect deleted data.
* ``host/conversation_revisions`` — the persisted ``assigned_revision`` of a conversation (§7):
  written once at creation from the host-derived canary key, moved only by an explicit transition.
* ``host/checkpoints`` (+ ``checkpoints_by_uuid``, ``checkpoints_by_conversation``) — SDK
  checkpoint entries staged under one run's ``(run_id, generation)`` fence, never history until a
  commit promotes them (§0.8). The accessors live in :mod:`rb2.history.checkpoints` and the
  lifecycle in :mod:`rb2.host.checkpoints` (T10).
* ``host/canary_salt`` — the per-deployment salt the bucket key is domain-separated with; generated
  once, on first use, never rotated in place.
* ``host/feature_flags`` — extension id → ``{enabled, updated_at, updated_by}``: the operator's
  switch for an extension the application put behind a feature flag (ADR 0166). Deployment state,
  not a tenant's: one row per flagged extension, and an absent row means the declared default.
  Read and written only by :mod:`rb2.core.feature_flags`.

Nothing here replicates: the host is the authority, and the aggregate these rows would ride to is
the legacy path being retired (the ``replicate=False`` on every table is that statement).
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, TypeVar

from rb2.db import (
    META_TABLE,
    Context,
    Database,
    KeyColumn,
    ModuleHandle,
    ReadView,
    Schema,
    WriteView,
    apply_schemas,
)
from rb2.db._native import StorageError

logger = logging.getLogger("history.host_schema")

T = TypeVar("T")

HOST = ModuleHandle("host")

#: The distribution that owns the ``host`` module id (``apply_schemas`` stamps and checks it).
HOST_OWNER = "ragbits"

# -> {project, tenant, principal, conversation_id, scope, mode, revision, generation,
#     admitted_at, released_at, status}
RUNS = HOST.table("runs", key=("run_id",), replicate=False)
# (index) -> {} — the conversation's runs, for revocation on erasure and the active-run check.
# Maintained ONLY by admit_run_in.
RUNS_BY_CONVERSATION = HOST.table("runs_by_conversation", key=("tenant", "conversation_id", "run_id"), replicate=False)
# (index) -> {} — the runtime scope's runs, for fencing a replaced generation. Maintained ONLY by
# admit_run_in.
RUNS_BY_SCOPE = HOST.table("runs_by_scope", key=("scope", "run_id"), replicate=False)

# -> {digest, status, outcome, tenant, conversation_id, decided_at}
COMMITS = HOST.table("commits", key=("run_id", "commit_id"), replicate=False)

# -> {reason, revoked_at, tenant, conversation_id}
CAPABILITY_REVOCATIONS = HOST.table("capability_revocations", key=("run_id",), replicate=False)

# -> {project, assigned_revision, assigned_at, key_kind, transitions: [{from, to, at}]}
CONVERSATION_REVISIONS = HOST.table("conversation_revisions", key=("tenant", "conversation_id"), replicate=False)

# -> {salt: bytes, created_at}; one row, key ("ragbits.canary.v1",)
CANARY_SALT = HOST.table("canary_salt", key=("name",), replicate=False)

# -> {enabled: bool, updated_at, updated_by: str | None} (ADR 0166). Maintained ONLY by
# :mod:`rb2.core.feature_flags`.
FEATURE_FLAGS = HOST.table("feature_flags", key=("extension_id",), replicate=False)

# -> {kind, subkey, key, entry, payload: bytes|None, entry_uuid, meta, tenant, conversation_id,
#     staged_at}
# Staged SDK checkpoints (ADR 0127 §0.8, T10). The key IS the fence: a row is addressable only
# under the (run_id, generation) that wrote it, so a replaced runtime cannot read, promote or
# delete its predecessor's staged state even with a forged capability — there is no key it could
# name. ``seq`` is allocated last-key+1 under the exclusive writer, which is what preserves the
# SDK's append order across subkeys and session rotations. Maintained ONLY by
# :mod:`rb2.history.checkpoints`.
CHECKPOINTS = HOST.table(
    "checkpoints",
    key=("run_id", KeyColumn("generation", "int"), KeyColumn("seq", "int")),
    replicate=False,
)
# (index) -> {} — per-entry dedup inside one run's fence, the staged counterpart of
# ``claude_sessions_by_uuid``. Maintained ONLY by :mod:`rb2.history.checkpoints`.
CHECKPOINTS_BY_UUID = HOST.table(
    "checkpoints_by_uuid",
    key=("run_id", KeyColumn("generation", "int"), "subkey", "entry_uuid"),
    replicate=False,
)
# (index) -> {staged_at} — the conversation's fences that hold staged rows: what erasure sweeps
# and what the abandoned-run cleanup enumerates without decoding a single payload. Maintained
# ONLY by :mod:`rb2.history.checkpoints`.
CHECKPOINTS_BY_CONVERSATION = HOST.table(
    "checkpoints_by_conversation",
    key=("tenant", "conversation_id", "run_id", KeyColumn("generation", "int")),
    replicate=False,
)

_ALL = [
    RUNS,
    RUNS_BY_CONVERSATION,
    RUNS_BY_SCOPE,
    COMMITS,
    CAPABILITY_REVOCATIONS,
    CONVERSATION_REVISIONS,
    CANARY_SALT,
    FEATURE_FLAGS,
    CHECKPOINTS,
    CHECKPOINTS_BY_UUID,
    CHECKPOINTS_BY_CONVERSATION,
]

HOST_SCHEMA = Schema(version=1, tables=list(_ALL))

# --- vocabulary ------------------------------------------------------------------------------------

RUN_ACTIVE = "active"
RUN_RELEASED = "released"

#: Commit status (ADR 0127 §0.7). ``unknown`` is never stored: it is the answer for a row that does
#: not exist, which is what a client sees when its acknowledgement was lost before the host decided.
COMMIT_UNKNOWN = "unknown"
COMMIT_COMMITTED = "committed"
COMMIT_REFUSED = "refused"
COMMIT_FAILED = "failed"
COMMIT_STATUSES = (COMMIT_COMMITTED, COMMIT_REFUSED, COMMIT_FAILED)

#: Revocation reasons the host writes; T16 and operator tooling may add their own strings.
REVOKED_RELEASED = "released"
REVOKED_ERASED = "erased"
REVOKED_REPLACED = "replaced_generation"
REVOKED_OPERATOR = "operator"

CANARY_SALT_NAME = "ragbits.canary.v1"
CANARY_DOMAIN_PRINCIPAL = "ragbits.canary.v1/principal"
CANARY_DOMAIN_CONVERSATION = "ragbits.canary.v1/conversation"
COMMIT_ID_DOMAIN = "ragbits.commit.v1"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --- errors ----------------------------------------------------------------------------------------


class HostSchemaError(RuntimeError):
    """Base of every refusal the host schema issues."""


class RunNotAdmitted(HostSchemaError):
    """The run id names no admitted run, or the run was released or revoked."""


class RunAlreadyAdmitted(HostSchemaError):
    """A run id was admitted twice — run ids are minted once, by the host."""


class CommitMismatch(HostSchemaError):
    """A commit id was reused for a different payload, or its run does not match the row."""


class CommitRefused(HostSchemaError):
    """Raised by a commit body to refuse the turn on policy or content grounds (ADR 0127 §4).

    The transaction rolls back; the outcome is recorded as ``refused`` in its own transaction.
    """

    def __init__(self, reason: str, **outcome: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.outcome = outcome


class RevisionAlreadyAssigned(HostSchemaError):
    """A conversation's revision is assigned once; a change is a transition."""


class RevisionTransitionRefused(HostSchemaError):
    """The transition's ``from`` revision is not the conversation's assigned revision."""


# --- records ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRecord:
    """One admitted run: what the host bound its capability to."""

    run_id: str
    project: str
    tenant: str
    principal: str | None
    conversation_id: str
    scope: str
    mode: str
    revision: str
    generation: int
    admitted_at: datetime
    released_at: datetime | None = None
    status: str = RUN_ACTIVE

    def as_row(self) -> dict:
        row = asdict(self)
        row.pop("run_id")
        return row

    @classmethod
    def from_row(cls, run_id: str, row: dict) -> RunRecord:
        return cls(run_id=run_id, **row)


@dataclass(frozen=True)
class CommitRecord:
    """The durable outcome of one ``(run_id, commit_id)``."""

    run_id: str
    commit_id: str
    digest: str
    status: str
    outcome: dict = field(default_factory=dict)
    tenant: str | None = None
    conversation_id: str | None = None
    decided_at: datetime | None = None

    @property
    def committed(self) -> bool:
        return self.status == COMMIT_COMMITTED

    def as_row(self) -> dict:
        return {
            "digest": self.digest,
            "status": self.status,
            "outcome": dict(self.outcome),
            "tenant": self.tenant,
            "conversation_id": self.conversation_id,
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_row(cls, run_id: str, commit_id: str, row: dict) -> CommitRecord:
        return cls(run_id=run_id, commit_id=commit_id, **row)


@dataclass(frozen=True)
class Revocation:
    run_id: str
    reason: str
    revoked_at: datetime
    tenant: str | None = None
    conversation_id: str | None = None


@dataclass(frozen=True)
class RevisionAssignment:
    tenant: str
    conversation_id: str
    project: str
    assigned_revision: str
    assigned_at: datetime
    key_kind: str
    transitions: list[dict] = field(default_factory=list)


# --- schema ----------------------------------------------------------------------------------------


def apply_host_schema(db: Database) -> dict[str, str]:
    """Create the host tables and stamp the format, additively.

    The serving boot applies every module's schema in one call through
    :func:`rb2.core.schemas.installed_schemas`, which now includes ``host``; this standalone
    form exists for tooling (an import target, a host started against an older file). It leaves
    the database's published replicating set and specs as the union of what was there and what
    ``host`` declares, because :func:`rb2.db.apply_schemas` publishes only the modules it was
    handed.
    """
    previous_replicating, previous_specs = db.replicating, dict(db.specs)
    actions = apply_schemas(db, {HOST.module_id: HOST_SCHEMA}, {HOST.module_id: HOST_OWNER})
    if previous_replicating is not None:
        db.replicating = previous_replicating | db.replicating
    db.specs = {**previous_specs, **db.specs}
    return actions


@dataclass(frozen=True)
class HostInspection:
    """What a read-only handle can say about the host schema, for operators and rehearsal."""

    present: bool
    format_version: int | None
    owner: str | None
    counts: dict[str, int]
    active_runs: int
    commits_by_status: dict[str, int]
    salt_present: bool

    def as_record(self) -> dict:
        return asdict(self)


def inspect_host_schema(db: Database) -> HostInspection:
    """Read-only inspection over one snapshot — works on ``open_sqlite(read_only=True)`` and
    ``open_postgres(read_only=True)`` handles as well as on a live host's database. Never
    creates a table: a database without the host schema reports ``present=False``."""
    with db.read() as view:
        tables = set(view.tables())
        present = all(t.full in tables for t in _ALL)
        stamp = view.get(META_TABLE, ("format", HOST.module_id)) if META_TABLE in tables else None
        counts = {t.name: view.count(t) for t in _ALL if t.full in tables}
        active = 0
        by_status: dict[str, int] = {}
        salt = False
        if present:
            active = sum(1 for _, row in view.prefix(RUNS) if row["status"] == RUN_ACTIVE)
            for _, row in view.prefix(COMMITS):
                by_status[row["status"]] = by_status.get(row["status"], 0) + 1
            salt = view.get(CANARY_SALT, (CANARY_SALT_NAME,)) is not None
    return HostInspection(
        present=present,
        format_version=None if stamp is None else int(stamp["version"]),
        owner=None if stamp is None else stamp.get("owner"),
        counts=counts,
        active_runs=active,
        commits_by_status=by_status,
        salt_present=salt,
    )


# --- transaction helpers ---------------------------------------------------------------------------


def _host(txn: WriteView) -> WriteView:
    """The same transaction, scoped to the host namespace. A caller inside a ``core``-scoped turn
    transaction may write host rows only through this — the namespace guard stays honest.

    A plain read view is namespaced by nothing and is handed back as it is, so the read-only half
    of :func:`begin_commit_in` works on a snapshot as well as inside the turn."""
    module_id = getattr(txn, "module_id", None)
    if module_id is None or module_id == HOST.module_id:
        return txn
    return txn.scoped(HOST.module_id)


#: The public name of :func:`_host`, for the modules that write host rows from inside a turn's
#: ``core``-scoped transaction (:mod:`rb2.history.checkpoints`, T10's promotion).
def host_scoped(txn: WriteView) -> WriteView:
    """The caller's transaction, scoped to the host namespace — see :func:`_host`."""
    return _host(txn)


def _write(
    db: Database, fn: Callable[[WriteView], T], *, tenant: str | None = None, conversation_id: str | None = None
) -> T:
    with db.write_sync(HOST.module_id, replicate=Context(tenant, conversation_id)) as txn:
        return fn(txn)


# --- runs ------------------------------------------------------------------------------------------


def admit_run_in(txn: WriteView, run: RunRecord) -> RunRecord:
    """Record an admitted run under its scope. A run id is minted once by the host; a second
    admission of the same id is refused rather than overwritten."""
    host = _host(txn)
    if host.get(RUNS, (run.run_id,)) is not None:
        raise RunAlreadyAdmitted(f"run {run.run_id!r} was already admitted")
    if run.generation < 0:
        raise ValueError("generation must be nonnegative")
    host.put(RUNS, (run.run_id,), run.as_row())
    host.put(RUNS_BY_CONVERSATION, (run.tenant, run.conversation_id, run.run_id), {})
    host.put(RUNS_BY_SCOPE, (run.scope, run.run_id), {})
    return run


def admit_run(db: Database, run: RunRecord) -> RunRecord:
    return _write(db, lambda txn: admit_run_in(txn, run), tenant=run.tenant, conversation_id=run.conversation_id)


def run_in(view: ReadView, run_id: str) -> RunRecord | None:
    row = view.get(RUNS, (run_id,))
    return None if row is None else RunRecord.from_row(run_id, row)


def get_run(db: Database, run_id: str) -> RunRecord | None:
    with db.read() as view:
        return run_in(view, run_id)


def runs_of_conversation_in(
    view: ReadView, tenant: str, conversation_id: str, *, active_only: bool = True
) -> list[RunRecord]:
    out: list[RunRecord] = []
    for key, _ in view.prefix(RUNS_BY_CONVERSATION, tenant, conversation_id):
        run = run_in(view, key[2])
        if run is not None and (not active_only or run.status == RUN_ACTIVE):
            out.append(run)
    return out


def runs_of_scope_in(view: ReadView, scope: str, *, active_only: bool = True) -> list[RunRecord]:
    out: list[RunRecord] = []
    for key, _ in view.prefix(RUNS_BY_SCOPE, scope):
        run = run_in(view, key[1])
        if run is not None and (not active_only or run.status == RUN_ACTIVE):
            out.append(run)
    return out


def release_run_in(
    txn: WriteView, run_id: str, *, reason: str = REVOKED_RELEASED, released_at: datetime | None = None
) -> RunRecord:
    """Step 6 of the turn (ADR 0127 §4): the run is over, its capability is revoked. Idempotent —
    releasing a released run changes nothing."""
    host = _host(txn)
    run = run_in(host, run_id)
    if run is None:
        raise RunNotAdmitted(f"run {run_id!r} was never admitted")
    if run.status == RUN_RELEASED:
        return run
    at = released_at or now_utc()
    released = RunRecord(**{**asdict(run), "status": RUN_RELEASED, "released_at": at})
    host.put(RUNS, (run_id,), released.as_row())
    revoke_capability_in(host, run_id, reason, revoked_at=at)
    return released


def release_run(db: Database, run_id: str, *, reason: str = REVOKED_RELEASED) -> RunRecord:
    return _write(db, lambda txn: release_run_in(txn, run_id, reason=reason))


# --- capability revocations ------------------------------------------------------------------------


def revoke_capability_in(txn: WriteView, run_id: str, reason: str, *, revoked_at: datetime | None = None) -> Revocation:
    """Stop honouring a run's capability. The first revocation wins; a later one with another
    reason is not recorded, so the audit trail keeps the cause that actually cut the run off."""
    host = _host(txn)
    existing = revocation_in(host, run_id)
    if existing is not None:
        return existing
    run = run_in(host, run_id)
    revocation = Revocation(
        run_id=run_id,
        reason=reason,
        revoked_at=revoked_at or now_utc(),
        tenant=None if run is None else run.tenant,
        conversation_id=None if run is None else run.conversation_id,
    )
    host.put(
        CAPABILITY_REVOCATIONS,
        (run_id,),
        {
            "reason": revocation.reason,
            "revoked_at": revocation.revoked_at,
            "tenant": revocation.tenant,
            "conversation_id": revocation.conversation_id,
        },
    )
    return revocation


def revoke_capability(db: Database, run_id: str, reason: str) -> Revocation:
    return _write(db, lambda txn: revoke_capability_in(txn, run_id, reason))


def revocation_in(view: ReadView, run_id: str) -> Revocation | None:
    row = view.get(CAPABILITY_REVOCATIONS, (run_id,))
    return None if row is None else Revocation(run_id=run_id, **row)


def revoke_conversation_in(
    txn: WriteView, tenant: str, conversation_id: str, reason: str = REVOKED_ERASED
) -> list[Revocation]:
    """Revoke every active run of a conversation — what erasure calls so a late write from a run
    that loaded the conversation before the delete cannot resurrect it."""
    host = _host(txn)
    return [
        revoke_capability_in(host, run.run_id, reason) for run in runs_of_conversation_in(host, tenant, conversation_id)
    ]


def revoke_replaced_generations_in(
    txn: WriteView, scope: str, current_generation: int, reason: str = REVOKED_REPLACED
) -> list[Revocation]:
    """Fence a replaced runtime: every active run of ``scope`` admitted under an older generation
    loses its capability (ADR 0127 §5, T16's "replaced generations lose write access")."""
    host = _host(txn)
    return [
        revoke_capability_in(host, run.run_id, reason)
        for run in runs_of_scope_in(host, scope)
        if run.generation < current_generation
    ]


def run_is_live_in(view: ReadView, run_id: str) -> RunRecord:
    """The run if its capability is still honoured, else :class:`RunNotAdmitted` saying why.
    The one check every session operation and every commit makes first."""
    run = run_in(view, run_id)
    if run is None:
        raise RunNotAdmitted(f"run {run_id!r} was never admitted")
    if run.status != RUN_ACTIVE:
        raise RunNotAdmitted(f"run {run_id!r} was released")
    revocation = revocation_in(view, run_id)
    if revocation is not None:
        raise RunNotAdmitted(f"run {run_id!r} capability was revoked ({revocation.reason})")
    return run


# --- commits ---------------------------------------------------------------------------------------


def _canonical(value: Any) -> bytes:
    def default(obj: Any) -> Any:
        if isinstance(obj, (bytes, bytearray, memoryview)):
            return {"$bytes": hashlib.sha256(bytes(obj)).hexdigest()}
        if isinstance(obj, datetime):
            return {"$datetime": obj.isoformat()}
        raise TypeError(f"not digestible: {type(obj).__name__}")

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=default).encode()


def payload_digest(record: Any) -> str:
    """SHA-256 over the prepared record: raw bytes as they are, anything else through a canonical
    JSON encoding (sorted keys, no whitespace; bytes and datetimes escaped by hash and ISO form).
    Two byte-identical or structurally identical records digest the same; that equality is what
    binds a commit id to its payload."""
    data = bytes(record) if isinstance(record, (bytes, bytearray, memoryview)) else _canonical(record)
    return hashlib.sha256(data).hexdigest()


def derive_commit_id(run_id: str, digest: str) -> str:
    """The canonical commit id for a run and a digest — deterministic so a runtime that retries
    the same prepared record after a lost acknowledgement presents the same id. A runtime may
    also mint its own id; the binding is checked either way."""
    h = hashlib.sha256()
    for part in (COMMIT_ID_DOMAIN, run_id, digest):
        raw = part.encode()
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()[:32]


def commit_status_in(view: ReadView, run_id: str, commit_id: str) -> CommitRecord | None:
    """``None`` is :data:`COMMIT_UNKNOWN`: the host has not decided (or never saw) this commit."""
    row = view.get(COMMITS, (run_id, commit_id))
    return None if row is None else CommitRecord.from_row(run_id, commit_id, row)


def commit_status(db: Database, run_id: str, commit_id: str) -> CommitRecord | None:
    with db.read() as view:
        return commit_status_in(view, run_id, commit_id)


def begin_commit_in(txn: WriteView, run_id: str, commit_id: str, digest: str) -> CommitRecord | None:
    """Inside the turn transaction, before any turn row is written: check the binding.

    Returns the existing record when this exact ``(run_id, commit_id, digest)`` was already
    decided — the caller answers from it and writes nothing. Raises :class:`CommitMismatch` when
    the id is reused with another digest, and :class:`RunNotAdmitted` when the run is not live.
    Returns ``None`` when the commit is new and the caller should proceed to write the turn and
    then :func:`record_commit_in` in the same transaction.
    """
    host = _host(txn)
    existing = commit_status_in(host, run_id, commit_id)
    if existing is not None:
        if existing.digest != digest:
            raise CommitMismatch(f"commit {commit_id!r} of run {run_id!r} was bound to another payload")
        return existing
    run_is_live_in(host, run_id)
    return None


def record_commit_in(
    txn: WriteView,
    run_id: str,
    commit_id: str,
    digest: str,
    status: str,
    outcome: dict | None = None,
    *,
    decided_at: datetime | None = None,
) -> CommitRecord:
    """Write the durable outcome row. In the turn's own transaction for ``committed`` (so the
    turn and its status land together or not at all); in a follow-up transaction for ``refused``
    and ``failed``, whose turn rolled back."""
    if status not in COMMIT_STATUSES:
        raise ValueError(f"commit status must be one of {COMMIT_STATUSES}, got {status!r}")
    host = _host(txn)
    existing = commit_status_in(host, run_id, commit_id)
    if existing is not None:
        if existing.digest != digest:
            raise CommitMismatch(f"commit {commit_id!r} of run {run_id!r} was bound to another payload")
        if existing.status == COMMIT_COMMITTED or existing.status == status:
            return existing  # a decided commit never changes its mind
    run = run_in(host, run_id)
    record = CommitRecord(
        run_id=run_id,
        commit_id=commit_id,
        digest=digest,
        status=status,
        outcome=dict(outcome or {}),
        tenant=None if run is None else run.tenant,
        conversation_id=None if run is None else run.conversation_id,
        decided_at=decided_at or now_utc(),
    )
    host.put(COMMITS, (run_id, commit_id), record.as_row())
    return record


def record_commit_failure(
    db: Database, run_id: str, commit_id: str, digest: str, status: str, outcome: dict | None = None
) -> CommitRecord | None:
    """Record ``refused`` / ``failed`` after the turn transaction rolled back. Returns ``None``
    when even this cannot be written (the store is down, or the claim is lost — in which case the
    status stays ``unknown``, which is the truth)."""
    try:
        return _write(db, lambda txn: record_commit_in(txn, run_id, commit_id, digest, status, outcome))
    except Exception:
        logger.exception("could not record %s outcome of commit %s/%s", status, run_id, commit_id)
        return None


def commit_once(
    db: Database,
    *,
    run_id: str,
    commit_id: str,
    digest: str,
    body: Callable[[WriteView], dict | None],
    module_id: str | None = None,
    context: Context | None = None,
) -> CommitRecord:
    """The one-transaction commit with its durable outcome (ADR 0127 §4 step 5).

    ``body(txn)`` writes the turn through the view it is given (scoped to ``module_id`` — the
    core's for a history turn — and journaled under ``context``) and returns the outcome the
    record should carry. In one write transaction: the binding is checked, the body runs, the
    ``committed`` row is written; the three commit together. A repeated identical commit runs no
    body and returns the stored record. ``body`` raising :class:`CommitRefused` rolls the turn back
    and records ``refused``; any other exception rolls back and records ``failed`` with the error's
    text (the exception is logged, not re-raised: the outcome *is* the answer, and the serve layer
    reports ``failed`` as ``turn_not_saved``). A lost claim (``ConversationClaimLost``) propagates:
    the run may not decide anything any more, and the status stays ``unknown``.
    """
    from rb2.db import ConversationClaimLost

    context = context or Context(kind="turn")

    def transaction(txn: WriteView) -> CommitRecord:
        existing = begin_commit_in(txn, run_id, commit_id, digest)
        if existing is not None:
            return existing
        outcome = body(txn) or {}
        return record_commit_in(txn, run_id, commit_id, digest, COMMIT_COMMITTED, outcome)

    try:
        with db.write_sync(module_id, replicate=context) as txn:
            return transaction(txn)
    except (ConversationClaimLost, CommitMismatch, RunNotAdmitted):
        raise
    except CommitRefused as refusal:
        recorded = record_commit_failure(
            db, run_id, commit_id, digest, COMMIT_REFUSED, {"reason": refusal.reason, **refusal.outcome}
        )
        return recorded or CommitRecord(run_id, commit_id, digest, COMMIT_REFUSED, {"reason": refusal.reason})
    except Exception as exc:
        logger.exception("commit %s/%s failed in the store", run_id, commit_id)
        outcome = {"error": f"{type(exc).__name__}: {exc}"}
        recorded = record_commit_failure(db, run_id, commit_id, digest, COMMIT_FAILED, outcome)
        return recorded or CommitRecord(run_id, commit_id, digest, COMMIT_FAILED, outcome)


# --- revision assignment and the canary key --------------------------------------------------------


def canary_salt_in(txn: WriteView) -> bytes:
    """The deployment's salt, generated on first use inside the caller's write transaction."""
    host = _host(txn)
    row = host.get(CANARY_SALT, (CANARY_SALT_NAME,))
    if row is not None:
        return bytes(row["salt"])
    salt = secrets.token_bytes(32)
    host.put(CANARY_SALT, (CANARY_SALT_NAME,), {"salt": salt, "created_at": now_utc()})
    return salt


def canary_salt(db: Database) -> bytes:
    """Read the salt from a snapshot when it exists (the hot path never takes the writer);
    generate it once otherwise."""
    with db.read() as view:
        row = view.get(CANARY_SALT, (CANARY_SALT_NAME,))
    if row is not None:
        return bytes(row["salt"])
    return _write(db, canary_salt_in)


def _domain_hash(domain: str, salt: bytes, fields: Iterable[str]) -> int:
    h = hashlib.sha256()
    for part in (domain.encode(), salt, *(f.encode() for f in fields)):
        h.update(len(part).to_bytes(4, "big"))
        h.update(part)
    return int.from_bytes(h.digest(), "big")


def canary_key(
    salt: bytes,
    *,
    project: str,
    tenant: str | None = None,
    principal: str | None = None,
    conversation_id: str | None = None,
) -> tuple[int, str]:
    """The bucket key of ADR 0127 §7 and which kind it is.

    Authenticated creation (``principal`` given, ``tenant`` required):
    ``H("ragbits.canary.v1/principal", salt, project, tenant, principal)``. Anonymous creation:
    ``H("ragbits.canary.v1/conversation", salt, project, conversation_id)`` over the host-issued
    conversation id. Every field is length-prefixed, so no concatenation of two fields can equal
    another pair; the domain string keeps a principal's bucket and a conversation's apart.
    """
    if principal is not None:
        if tenant is None:
            raise ValueError("a principal key needs the tenant")
        return _domain_hash(CANARY_DOMAIN_PRINCIPAL, salt, (project, tenant, principal)), "principal"
    if conversation_id is None:
        raise ValueError("an anonymous key needs the host-issued conversation id")
    return _domain_hash(CANARY_DOMAIN_CONVERSATION, salt, (project, conversation_id)), "conversation"


def choose_revision(key: int, revisions: Sequence[tuple[str, int]]) -> str:
    """``key mod total_weight`` walked over the revisions in declared order — the launcher's
    ``assigned_revision`` arithmetic, so the rollout runbook's rules keep holding. A single
    revision (or a single one with weight) needs no salt lookup: it is simply chosen."""
    if not revisions:
        raise ValueError("no revisions declared")
    total = sum(weight for _, weight in revisions)
    if total <= 0:
        raise ValueError("revision weights sum to zero")
    if any(weight < 0 for _, weight in revisions):
        raise ValueError("revision weights must be nonnegative")
    bucket = key % total
    for revision, weight in revisions:
        if bucket < weight:
            return revision
        bucket -= weight
    raise AssertionError("unreachable: bucket exceeds total weight")


def assigned_revision_in(view: ReadView, tenant: str, conversation_id: str) -> RevisionAssignment | None:
    row = view.get(CONVERSATION_REVISIONS, (tenant, conversation_id))
    return None if row is None else RevisionAssignment(tenant=tenant, conversation_id=conversation_id, **row)


def assigned_revision(db: Database, tenant: str, conversation_id: str) -> str | None:
    with db.read() as view:
        assignment = assigned_revision_in(view, tenant, conversation_id)
    return None if assignment is None else assignment.assigned_revision


def assign_revision_in(
    txn: WriteView,
    tenant: str,
    conversation_id: str,
    revision: str,
    *,
    project: str,
    key_kind: str,
    assigned_at: datetime | None = None,
) -> RevisionAssignment:
    """Persist the revision chosen at creation. Assigned once: a second call with the same
    revision is a no-op returning the row (an import re-run, a retried creation), with another
    revision a :class:`RevisionAlreadyAssigned` — nothing re-buckets, ever."""
    host = _host(txn)
    existing = assigned_revision_in(host, tenant, conversation_id)
    if existing is not None:
        if existing.assigned_revision != revision:
            raise RevisionAlreadyAssigned(
                f"conversation {conversation_id!r} is assigned {existing.assigned_revision!r}; "
                f"moving it to {revision!r} is a transition"
            )
        return existing
    assignment = RevisionAssignment(
        tenant=tenant,
        conversation_id=conversation_id,
        project=project,
        assigned_revision=revision,
        assigned_at=assigned_at or now_utc(),
        key_kind=key_kind,
    )
    host.put(
        CONVERSATION_REVISIONS,
        (tenant, conversation_id),
        {
            "project": project,
            "assigned_revision": revision,
            "assigned_at": assignment.assigned_at,
            "key_kind": key_kind,
            "transitions": [],
        },
    )
    return assignment


def transition_revision_in(
    txn: WriteView, tenant: str, conversation_id: str, *, from_revision: str, to_revision: str
) -> RevisionAssignment:
    """Move one conversation through an explicit transition (ADR 0127 §7). The compatibility
    check (``compatible_with``) and the drain of active turns are the caller's (T19); this records
    the move only when ``from_revision`` really is the assigned one."""
    host = _host(txn)
    existing = assigned_revision_in(host, tenant, conversation_id)
    if existing is None or existing.assigned_revision != from_revision:
        raise RevisionTransitionRefused(
            f"conversation {conversation_id!r} is not on revision {from_revision!r}"
            + ("" if existing is None else f" (it is on {existing.assigned_revision!r})")
        )
    if from_revision == to_revision:
        return existing
    transitions = [*existing.transitions, {"from": from_revision, "to": to_revision, "at": now_utc()}]
    host.put(
        CONVERSATION_REVISIONS,
        (tenant, conversation_id),
        {
            "project": existing.project,
            "assigned_revision": to_revision,
            "assigned_at": existing.assigned_at,
            "key_kind": existing.key_kind,
            "transitions": transitions,
        },
    )
    return RevisionAssignment(**{**asdict(existing), "assigned_revision": to_revision, "transitions": transitions})


def conversations_on_revision_in(view: ReadView, tenant: str, revision: str) -> list[str]:
    """Which conversations of a tenant are assigned to ``revision`` — what retirement refuses on."""
    return [key[1] for key, row in view.prefix(CONVERSATION_REVISIONS, tenant) if row["assigned_revision"] == revision]


def host_tables_present(db: Database) -> bool:
    """Whether a database has the host tables at all (a legacy file opened by a tool may not)."""
    try:
        with db.read() as view:
            tables = set(view.tables())
    except StorageError:
        return False
    return all(t.full in tables for t in _ALL)
