"""The conversation-scoped storage service: the whole surface a runtime has, and nothing beside it.

ADR 0127 §3. A runtime holds no database credential, no DSN, no encryption key and no privileged
project token. It holds a :class:`~rb2.host.capability.SessionScope` the host signed for one
admitted run, and it reaches the store only through the operations below — each of which is
*bounded* (a page size, a byte cap, one conversation) and *typed* (a dataclass in, a dataclass
out, never a row and never a query).

**What is deliberately absent** is the design: there is no ``execute``, no ``table``, no
``WriteView``, no namespace argument, no conversation listing and no tenant-wide read. Erasure,
sharing, settings and the console's cross-conversation reads are host services behind *other*
interfaces. A capability cannot reach them because this class does not implement them, not
because a check refuses them — the strongest form the boundary can take.

**Revalidation is per operation, not per session.** :class:`ConversationSession` is a handle over
a token, not a cached decision: every method re-runs :meth:`SessionAuthority.revalidate`, which
in one snapshot re-decides five things that can each change mid-turn —

1. the signature and expiry of the capability (:mod:`rb2.host.capability`);
2. the run is still admitted, released by nobody, revoked by nothing
   (:func:`~rb2.history.host_schema.run_is_live_in`);
3. the capability's every scope field still equals the admitted run's — a replica compromise or a
   leaked secret buys a forged token, and the run record is the second, unforgeable copy;
4. the generation is the run's current one, so a replaced runtime's late write is fenced;
5. the conversation has not been erased and the principal's permission still covers the operation.

Nothing is memoised between calls. The cost is one snapshot read per operation, which is the
correct price for "a share withdrawn mid-turn stops the next read" and "erasure invalidates live
capabilities" being true rather than nearly true.

**Where the writes are.** Reads are served here in full. The three operations that *write through
the host's own pipeline* — ``commit`` (redaction, encryption, extension hooks, the one-transaction
write), ``checkpoint`` (run-fenced staged rows) and ``emit`` (the client event channel) — are
declared here and dispatched to handlers the owning host installs. A host without them refuses the
operation (:class:`~rb2.host.errors.UnsupportedOperation`) rather than improvising a weaker
version of a pipeline that belongs to someone else.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from rb2.db import Context, Database, ReadView, WriteView, pack_key, prefix_range

from rb2.core.store import Permission, owned_by
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history.blobs import ORIGIN_GENERATED, BlobRead, BlobStore, is_blob_ref, record_blob_refs
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.tables import AGUI_EVENTS, CONVERSATION_BLOBS, CONVERSATIONS, CORE, MEMORY_JOURNAL

from . import capability as cap
from .capability import SessionScope
from .errors import (
    BadRequest,
    CapabilityInvalid,
    CapabilityRevoked,
    CommitConflict,
    ConversationErased,
    NotFound,
    NotPermitted,
    StaleGeneration,
    UnsupportedOperation,
)
from .files import MAX_FILE_BYTES, FilePolicy, HostFileService
from .observability import host_metrics

logger = logging.getLogger("host.session")

#: Pages are clamped, never refused: a runtime asking for more than the host serves gets the
#: host's maximum and a cursor, which is the answer it would have arrived at anyway. Refusing
#: would make a bound this surface owns look like a caller error.
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500

# Bytes, on the other hand, refuse: there is no partial upload that means anything, and silently
# truncating an attachment would corrupt it. The cap itself lives with the storage half that
# enforces it — ``MAX_FILE_BYTES`` is imported from :mod:`rb2.host.files` above, so a host still
# reads every bound of this surface in one place.

#: Every operation this surface serves. The transport dispatches by this name and by nothing
#: else, so a route that is not here cannot be reached, and a name here that loses its method is
#: a startup failure rather than a 404 at the moment a runtime needs it.
OPERATIONS = (
    "history",
    "continuation",
    "memory",
    "files.get",
    "files.put",
    "files.reference",
    "checkpoint",
    "checkpoint.load",
    "checkpoint.subkeys",
    "commit",
    "commit_status",
    "emit",
)


#: How a failed revalidation is named on the metric (T20). Keyed by exception class name so this
#: table does not import :mod:`rb2.host.errors` in a different order than the module already
#: does, and so an error class added later lands in ``error`` rather than inventing a series.
_CAPABILITY_OUTCOMES = {
    "CapabilityInvalid": "invalid",
    "CapabilityExpired": "expired",
    "CapabilityRevoked": "revoked",
    "StaleGeneration": "stale_generation",
    "NotPermitted": "not_permitted",
    "ConversationErased": "conversation_erased",
}


def _event_count(outcome: Mapping[str, Any] | None) -> int | None:
    """How many events the commit actually wrote, if the pipeline said so (T20)."""
    events = (outcome or {}).get("events")
    return events if isinstance(events, int) and not isinstance(events, bool) else None


def _commit_reason(reason: Any) -> str:
    """A refusal reason as a metric label. The pipeline's ``REFUSED_*`` strings are already a
    closed vocabulary; anything else — a reason a later task adds — lands in ``other`` rather than
    opening the label up (T20)."""
    from .observability import COMMIT_REASONS

    return reason if reason in COMMIT_REASONS else ("none" if reason is None else "other")


# --- typed results ------------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoryPage:
    """One bounded page of this conversation's event log.

    ``cursor`` is the ``seq`` to pass as ``after_seq`` for the next page, and is ``None`` exactly
    when the page is the last one — a runtime pages until it is ``None`` and never has to reason
    about whether a short page means the end.
    """

    events: list[dict]
    cursor: int | None
    page_size: int

    @property
    def exhausted(self) -> bool:
        return self.cursor is None

    def as_wire(self) -> dict:
        return {"events": self.events, "cursor": self.cursor, "page_size": self.page_size}

    @classmethod
    def from_wire(cls, body: dict) -> HistoryPage:
        return cls(events=list(body["events"]), cursor=body["cursor"], page_size=int(body["page_size"]))


@dataclass(frozen=True)
class Continuation:
    """The SDK continuation state a runtime needs to resume the conversation: the memory
    journal's head, the adapter's stored state and the conversation's own registry facts.

    Never the conversation *row*: ``sdk``, ``provider_session_id`` and ``turn_index`` are what an
    adapter continues from, while ``user_id``, ``title`` and the timestamps are the host's and are
    not handed to a runtime that has no use for them.
    """

    sdk: str | None
    provider_session_id: str | None
    journal_head: int | None
    next_turn_index: int
    exists: bool
    adapter_state: dict = field(default_factory=dict)

    def as_wire(self) -> dict:
        return {
            "sdk": self.sdk,
            "provider_session_id": self.provider_session_id,
            "journal_head": self.journal_head,
            "next_turn_index": self.next_turn_index,
            "exists": self.exists,
            "adapter_state": self.adapter_state,
        }

    @classmethod
    def from_wire(cls, body: dict) -> Continuation:
        return cls(
            sdk=body["sdk"],
            provider_session_id=body["provider_session_id"],
            journal_head=body["journal_head"],
            next_turn_index=int(body["next_turn_index"]),
            exists=bool(body["exists"]),
            adapter_state=dict(body.get("adapter_state") or {}),
        )


@dataclass(frozen=True)
class MemoryView:
    """The conversation-scoped memory the policy permits, materialised from the journal.

    Conversation memory only. User memory is an application capability resolved by the host
    before dispatch (ADR 0127 §5) and is not reachable from here at any page size.
    """

    entries: list
    head_seq: int | None

    def as_wire(self) -> dict:
        return {"entries": self.entries, "head_seq": self.head_seq}

    @classmethod
    def from_wire(cls, body: dict) -> MemoryView:
        return cls(entries=list(body["entries"]), head_seq=body["head_seq"])


@dataclass(frozen=True)
class FileBytes:
    """An authorized attachment's bytes, whole. Reachable only through the server-written link
    between this conversation and the blob — a ref merely *mentioned* in a transcript is not a
    grant (``AguiStore.owns_blob``'s rule, enforced here against this conversation alone).

    The materialised form, for a caller that wants the file in one piece.
    :meth:`ConversationSession.files_open` is the same read without the copy, and is what the
    transport uses: an attachment is copied to its consumer a chunk at a time, never assembled
    twice on the way out (ADR 0127 §4 step 3, "nothing is pushed whole").
    """

    ref: str
    media_type: str
    data: bytes

    @property
    def byte_size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class CommitOutcome:
    """The durable outcome of a commit, and the answer to a lost acknowledgement.

    ``status`` is one of :data:`~rb2.history.host_schema.COMMIT_UNKNOWN`, ``committed``,
    ``refused`` or ``failed``. ``unknown`` means the host has not decided — the runtime retries
    the commit with the *same* ``commit_id``; any other status is final and is answered from the
    record without writing anything (ADR 0127 §0.7, §4 step 6).
    """

    commit_id: str
    status: str
    digest: str | None = None
    outcome: dict = field(default_factory=dict)
    decided_at: datetime | None = None

    @property
    def decided(self) -> bool:
        return self.status != hs.COMMIT_UNKNOWN

    @property
    def committed(self) -> bool:
        return self.status == hs.COMMIT_COMMITTED

    @classmethod
    def unknown(cls, commit_id: str) -> CommitOutcome:
        return cls(commit_id=commit_id, status=hs.COMMIT_UNKNOWN)

    @classmethod
    def of(cls, record: hs.CommitRecord) -> CommitOutcome:
        return cls(
            commit_id=record.commit_id,
            status=record.status,
            digest=record.digest,
            outcome=dict(record.outcome),
            decided_at=record.decided_at,
        )

    def as_wire(self) -> dict:
        return {
            "commit_id": self.commit_id,
            "status": self.status,
            "digest": self.digest,
            "outcome": self.outcome,
            "decided_at": None if self.decided_at is None else self.decided_at.isoformat(),
        }

    @classmethod
    def from_wire(cls, body: dict) -> CommitOutcome:
        decided = body.get("decided_at")
        return cls(
            commit_id=body["commit_id"],
            status=body["status"],
            digest=body.get("digest"),
            outcome=dict(body.get("outcome") or {}),
            decided_at=None if decided is None else datetime.fromisoformat(decided),
        )


# --- the seams the host fills in ------------------------------------------------------------------


class PermissionResolver(Protocol):
    """What the host asks about the principal behind a capability, on every operation.

    Called with the *verified* scope and a read snapshot already open, so a resolver consulting
    the sharing extension's tables reads them from the same instant as the run record it is being
    reconciled against. Returning :data:`Permission.NONE` refuses the operation.
    """

    def __call__(self, view: ReadView, scope: SessionScope) -> Permission: ...


def owner_only_permission(view: ReadView, scope: SessionScope) -> Permission:
    """The closed default: a conversation reaches its owner and nobody else.

    Deliberately not "allow, the host checked at admission". Admission *did* check, but the whole
    reason revalidation exists is that the answer can change while the run is in flight, and a
    default that trusts the admission would make every deployment without a sharing extension the
    one deployment where it cannot. This is :class:`~rb2.core.access.OwnerOnlyAccess`'s rule
    against the principal id the capability carries.

    A conversation with no row yet is the first turn of a new one: the run was admitted for it,
    so it is the capability holder's to write. A row owned by nobody (``user_id`` null — the
    anonymous deployments) is readable and writable by the anonymous scope alone.
    """
    row = view.get(CONVERSATIONS, (scope.tenant, scope.conversation_id))
    if row is None:
        return Permission.WRITE
    if row.get("status") == "deleted":
        return Permission.NONE
    owner = row.get("user_id")
    if owner is None and scope.principal is None:
        return Permission.WRITE
    if scope.principal is None:
        return Permission.NONE
    return Permission.WRITE if owned_by(owner, scope.principal, allow_null_owner=False) else Permission.NONE


class CommitPipeline(Protocol):
    """The host's one-transaction commit (ADR 0127 §4 step 5), installed by whoever owns it.

    The session service does not implement this and must not: redaction (ADR 0057), encryption
    (ADR 0082), the persistence policy (ADR 0083) and the extension ``in_commit`` hooks all run in
    the host, and a second implementation of them behind a capability would be a second policy.
    What the session service *does* own is everything around it — the capability is revalidated,
    the payload is digested, the id is bound, and the outcome is durable — so a pipeline
    implementor writes the turn and nothing else.

    Returns the outcome dict to record. Raising :class:`~rb2.history.host_schema.CommitRefused`
    refuses the turn; any other exception records ``failed``.

    **Preparation is a phase of its own.** A pipeline whose work includes anything slow or
    outward-facing — a credential scan over the whole turn, a persistence policy that calls a key
    service — also implements :class:`CommitPreparer`, and :meth:`ConversationSession.commit` runs
    that *before* the transaction is opened and hands its result here as ``record``. The seam is
    what keeps the rule "no transaction is held open across an agent or a network call" enforceable
    at the one place the transaction is opened, instead of being a note in each pipeline.

    :class:`~rb2.host.commit_pipeline.HostCommitPipeline` is the implementation ragbits ships.
    """

    def __call__(self, txn: WriteView, scope: SessionScope, record: Any) -> dict | None: ...


class CommitPreparer(Protocol):
    """The optional phase-one half of a :class:`CommitPipeline`: everything done with nothing open.

    Called on the verified scope and the runtime's submitted record before any transaction exists,
    and its return value is what the pipeline is then handed inside the transaction. Raising
    :class:`~rb2.history.host_schema.CommitRefused` refuses the turn, and the refusal is recorded
    durably exactly as one raised inside the transaction would be — a retry of the same record is
    answered from the record rather than re-running the preparation.
    """

    def prepare(self, scope: SessionScope, record: dict) -> Any: ...


class CheckpointWriter(Protocol):
    """Appends SDK checkpoint entries under the run's fence, ``staged`` until a commit promotes
    them (ADR 0127 §0.8, §4). Returns how many entries were staged.

    A writer that also answers ``load`` / ``subkeys`` (:class:`CheckpointReader`) serves the two
    read operations as well; one that does not leaves them :class:`UnsupportedOperation`, which is
    the honest answer for a host whose checkpoint path is write-only. The reader is looked up on
    the installed writer rather than injected separately, because a checkpoint read that came from
    a different implementation than the write would be reading somebody else's fence.

    :class:`~rb2.host.checkpoints.HostCheckpoints` is the implementation ragbits ships.
    """

    def __call__(self, scope: SessionScope, entries: list) -> int: ...


class CheckpointReader(Protocol):
    """The read half of the checkpoint surface: what a resume *of this run* is entitled to see —
    the conversation's committed SDK state followed by this fence's staged tail, and never another
    run's."""

    def load(self, scope: SessionScope, kind: str, key: dict | None = None) -> list: ...

    def subkeys(self, scope: SessionScope, kind: str, key: dict | None = None) -> list[str]: ...


class EventEmitter(Protocol):
    """Streams one wire event back to the client through the host's dispatch channel."""

    def __call__(self, scope: SessionScope, event: dict) -> None: ...


# --- the authority ------------------------------------------------------------------------------


class SessionAuthority:
    """Mints conversation capabilities, and is the only thing that honours one.

    One per host process, constructed beside the database in the lifespan. Holding the
    :class:`~rb2.db.Database` is what makes the boundary real: the handle stops here, and every
    caller on the far side of a transport has a token instead.
    """

    def __init__(
        self,
        db: Database,
        *,
        secret: bytes | None = None,
        permissions: PermissionResolver | None = None,
        blobs: BlobStore | None = None,
        files: HostFileService | None = None,
        file_policy: FilePolicy | None = None,
        journal: MemoryJournalStore | None = None,
        commit_pipeline: CommitPipeline | None = None,
        checkpoints: CheckpointWriter | None = None,
        emitter: EventEmitter | None = None,
        ttl_seconds: int = cap.DEFAULT_TTL_SECONDS,
        max_page_size: int = MAX_PAGE_SIZE,
        max_file_bytes: int = MAX_FILE_BYTES,
        clock: Callable[[], datetime] = cap.now_utc,
    ) -> None:
        self.db = db
        # A per-process random secret unless the deployment shares one: a restart then revokes
        # every outstanding capability, which is right, because the runs they named are gone too.
        self.secret = secret if secret is not None else (cap.secret_from_env() or cap.new_secret())
        self.permissions: PermissionResolver = permissions or owner_only_permission
        self.blobs = blobs
        # The file service is what the files operations actually call: it holds the store handle,
        # the size cap and the content rules, and is the only object here that knows where bytes
        # live. A host may hand one in already configured (``files=``) — the shape a bucket-backed
        # or credentialed store arrives in — or hand in a plain store and let the authority build
        # the default policy around it, which is what every host does today.
        self.files = files
        self.journal = journal or MemoryJournalStore(db)
        self.commit_pipeline = commit_pipeline
        self.checkpoints = checkpoints
        self.emitter = emitter
        self.ttl_seconds = ttl_seconds
        self.max_page_size = max(1, min(max_page_size, MAX_PAGE_SIZE))
        self.max_file_bytes = max_file_bytes
        if self.files is None and blobs is not None:
            self.files = HostFileService(blobs, policy=file_policy or FilePolicy(max_bytes=max_file_bytes))
        elif self.files is not None and file_policy is not None:
            raise ValueError("pass either a configured file service or a file policy to build one, not both")
        self.clock = clock

    # -- minting ---------------------------------------------------------------------------------

    def issue(self, run: hs.RunRecord, *, ttl_seconds: int | None = None) -> str:
        """The capability for an admitted run (ADR 0127 §4 step 1).

        The scope is read off the run record, never off an argument: a caller cannot ask for a
        capability naming a conversation other than the one it admitted, because it does not get
        to say which conversation. The run must be live at minting — issuing against a released
        or revoked run would hand out a credential the very next operation would refuse.
        """
        with self.db.read() as view:
            hs.run_is_live_in(view, run.run_id)
        issued = self.clock()
        scope = SessionScope(
            project=run.project,
            tenant=run.tenant,
            principal=run.principal,
            conversation_id=run.conversation_id,
            run_id=run.run_id,
            generation=run.generation,
            revision=run.revision,
            mode=run.mode,
            issued_at=issued,
            expires_at=issued,
        ).renewed(ttl_seconds=ttl_seconds or self.ttl_seconds, at=issued)
        # T20: a capability minted for a live run is what "the host admitted a turn" means on this
        # surface, and it is the correlation point between an admission, the runtime generation it
        # was fenced to, and the commit that ends it. The counter carries the *mode* and nothing
        # else — not the run, not the conversation, not the generation.
        host_metrics().admitted("admitted")
        return cap.mint(scope, self.secret)

    def renew(self, token: str, *, ttl_seconds: int | None = None) -> str:
        """A fresh window on a still-valid capability. Host-initiated only (ADR 0127 §3): this is
        called from the host's dispatch loop when a turn's budget is extended, never from a route
        a runtime can reach, so a runtime cannot extend its own reach by asking."""
        scope, _ = self.revalidate(token, required=Permission.READ)
        return cap.mint(scope.renewed(ttl_seconds=ttl_seconds or self.ttl_seconds, at=self.clock()), self.secret)

    # -- the one check ---------------------------------------------------------------------------

    def revalidate(self, token: str, *, required: Permission = Permission.READ) -> tuple[SessionScope, hs.RunRecord]:
        """Verify, reconcile and re-authorize — the gate every operation goes through.

        Ordered cheapest-first and fail-closed at every step: signature, expiry, then one snapshot
        in which the run record, the generation, the conversation's liveness and the principal's
        permission are all decided together. Reading them from one snapshot is what stops the
        erasure race: a conversation cannot be alive for the permission check and erased for the
        write, because both see the same instant.
        """
        # T20: the outcome of this one gate is the host's whole capability story — a forged
        # token, an expired one, a revoked run and a replaced runtime are four different operator
        # facts and four different things the runtime must do next, so they are counted apart.
        # Nothing identifying is recorded: the counter's only labels are the outcome and the
        # host's execution mode.
        metrics = host_metrics()
        try:
            scope = cap.verify(token, self.secret, at=self.clock())
            with self.db.read() as view:
                run = self._reconcile(view, scope)
                self._authorize(view, scope, required)
        except BaseException as exc:
            metrics.capability_checked(_CAPABILITY_OUTCOMES.get(type(exc).__name__, "error"))
            raise
        metrics.capability_checked("ok")
        return scope, run

    def _reconcile(self, view: ReadView, scope: SessionScope) -> hs.RunRecord:
        """The capability's claims against the run the host actually admitted.

        A verified signature proves this host minted the token. It does not prove the token is
        *current*, and with a shared secret it does not prove which replica minted it. The run
        record is the second copy, written by the admitting host and unreachable from a runtime,
        so a claim that disagrees with it loses — whatever the signature says.
        """
        try:
            run = hs.run_is_live_in(view, scope.run_id)
        except hs.RunNotAdmitted as exc:
            revocation = hs.revocation_in(view, scope.run_id)
            if revocation is not None and revocation.reason == hs.REVOKED_REPLACED:
                # Fenced by a newer generation of the same runtime scope
                # (:func:`~rb2.history.host_schema.revoke_replaced_generations_in`, T16). The
                # runtime is told ``stale_generation`` rather than ``capability_revoked``, because
                # agent-image v2 makes them different instructions: exit, versus stop and report.
                # A claim whose generation simply disagrees with the record is answered the same
                # way below; this is the case where the record itself moved on.
                raise StaleGeneration from exc
            if revocation is not None or hs.run_in(view, scope.run_id) is not None:
                # Admitted once, not honoured now: released, erased or revoked.
                raise CapabilityRevoked from exc
            # Never admitted at all — a forged or guessed run id looks exactly like a stale one.
            raise CapabilityInvalid from exc
        bound = (
            run.project == scope.project
            and run.tenant == scope.tenant
            and run.principal == scope.principal
            and run.conversation_id == scope.conversation_id
            and run.revision == scope.revision
            and run.mode == scope.mode
        )
        if not bound:
            logger.warning("capability for run %s disagrees with the admitted run; refusing", scope.run_id)
            raise CapabilityInvalid
        if run.generation != scope.generation:
            # Not "invalid": the token was genuine and the runtime has simply been replaced, and
            # agent-image v2 requires it to exit rather than retry on precisely this answer.
            raise StaleGeneration
        return run

    def _authorize(self, view: ReadView, scope: SessionScope, required: Permission) -> None:
        row = view.get(CONVERSATIONS, (scope.tenant, scope.conversation_id))
        if row is not None and row.get("status") == "deleted":
            raise ConversationErased
        permission = self.permissions(view, scope)
        if required is Permission.WRITE and not permission.can_write:
            raise NotPermitted
        if required is Permission.READ and not permission.can_read:
            raise NotPermitted

    # -- opening ---------------------------------------------------------------------------------

    def open(self, token: str) -> ConversationSession:
        """A handle on the conversation this capability names.

        Revalidates once here so an unusable capability is refused at the door rather than at the
        first operation — and then again inside every operation, because the door proves nothing
        about the moment the operation runs.
        """
        self.revalidate(token, required=Permission.READ)
        return ConversationSession(self, token)


# --- the session --------------------------------------------------------------------------------


class ConversationSession:
    """The capability, as something a runtime can call. ADR 0127 §3's operation table, entire.

    Not a database handle and not a cached authorization: it holds a token and an authority, and
    every method below begins by re-deciding whether the token still means anything. Its methods
    take no tenant, conversation, table or namespace argument — there is nothing on this surface
    that could name another conversation, which is why "a request for someone else's data" is not
    a case it has to refuse.
    """

    def __init__(self, authority: SessionAuthority, token: str) -> None:
        self._authority = authority
        self._token = token

    @property
    def scope(self) -> SessionScope:
        """The verified scope, re-checked. A property rather than a stored field so that reading
        it cannot report a capability that has since been revoked."""
        scope, _ = self._authority.revalidate(self._token)
        return scope

    # -- reads -----------------------------------------------------------------------------------

    def history(self, *, after_seq: int | None = None, limit: int | None = None) -> HistoryPage:
        """A bounded page of this conversation's event log, oldest first.

        ``after_seq`` is the previous page's ``cursor`` — a plain sequence number, not an opaque
        token, because it is meaningful only within a conversation the caller is already bound to
        and there is nothing in it to sign. It cannot be used to walk out of the conversation: the
        scan's prefix is the scope's, so an ``after_seq`` from another conversation simply lands
        in this one's ordering.
        """
        started = time.perf_counter()
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        size = self._page_size(limit)
        if after_seq is not None and (not isinstance(after_seq, int) or isinstance(after_seq, bool) or after_seq < 0):
            raise BadRequest
        lo, hi = prefix_range(scope.tenant, scope.conversation_id)
        if after_seq is not None:
            lo = pack_key(scope.tenant, scope.conversation_id, after_seq + 1)
        with self._authority.db.read() as view:
            # One row over the page: the cheapest way to know whether a cursor is warranted
            # without a second scan or a count.
            rows = view.range(AGUI_EVENTS, lo=lo, hi=hi, limit=size + 1)
        more = len(rows) > size
        rows = rows[:size]
        events = [
            {"seq": key[2], "turn_index": row["turn_index"], "run_id": row.get("run_id"), "event": row["event"]}
            for key, row in rows
        ]
        cursor = events[-1]["seq"] if (more and events) else None
        host_metrics().read_served("history", seconds=time.perf_counter() - started, rows=len(events))
        return HistoryPage(events=events, cursor=cursor, page_size=size)

    def continuation(self) -> Continuation:
        """What the SDK needs to continue this conversation — and only that."""
        started = time.perf_counter()
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        with self._authority.db.read() as view:
            row = view.get(CONVERSATIONS, (scope.tenant, scope.conversation_id))
            head = view.last(MEMORY_JOURNAL, scope.tenant, scope.conversation_id)
            last_event = view.last(AGUI_EVENTS, scope.tenant, scope.conversation_id)
        exists = row is not None and row.get("status") != "deleted"
        next_index = 0 if last_event is None else int(last_event[1]["turn_index"]) + 1
        host_metrics().read_served("continuation", seconds=time.perf_counter() - started, rows=1 if exists else 0)
        return Continuation(
            sdk=None if not exists else (row or {}).get("sdk"),
            provider_session_id=None if not exists else (row or {}).get("provider_session_id"),
            journal_head=None if head is None else head[0][2],
            next_turn_index=next_index,
            exists=exists,
            adapter_state=dict(((row or {}).get("metadata") or {}).get("adapter_state") or {}) if exists else {},
        )

    def memory(self) -> MemoryView:
        """The conversation's memory, folded from its journal. Conversation scope only."""
        started = time.perf_counter()
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        folded = self._authority.journal.materialize(scope.tenant, scope.conversation_id)
        if folded is None:
            host_metrics().read_served("memory", seconds=time.perf_counter() - started, rows=0, byte_size=0)
            return MemoryView(entries=[], head_seq=None)
        payload, head = folded
        try:
            entries = json.loads(payload)
        except ValueError:
            logger.exception("memory journal of conversation %s did not fold to JSON", scope.conversation_id)
            entries = []
        # The payload's length is already in hand, so the byte count costs nothing; a read that
        # had to be re-serialised to be weighed is recorded by rows alone.
        host_metrics().read_served(
            "memory", seconds=time.perf_counter() - started, rows=len(entries), byte_size=len(payload)
        )
        return MemoryView(entries=list(entries), head_seq=head)

    def commit_status(self, commit_id: str) -> CommitOutcome:
        """The durable outcome of ``(this run, commit_id)`` — how a lost acknowledgement is
        resolved before any retry (ADR 0127 §4 step 6).

        Keyed by the *capability's* run, so a commit id is only ever looked up under the run that
        could have made it: another run's outcome is not reachable by guessing an id.
        """
        started = time.perf_counter()
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        if not isinstance(commit_id, str) or not commit_id:
            raise BadRequest
        with self._authority.db.read() as view:
            record = hs.commit_status_in(view, scope.run_id, commit_id)
        host_metrics().read_served(
            "commit_status", seconds=time.perf_counter() - started, rows=0 if record is None else 1
        )
        return CommitOutcome.unknown(commit_id) if record is None else CommitOutcome.of(record)

    # -- files -----------------------------------------------------------------------------------

    def files_open(self, ref: str) -> BlobRead:
        """An authorized attachment as a stream — media type, size, and the bytes in chunks.

        The streamed read is the primary one (ADR 0127 §4 step 3: attachment bytes are fetched
        *on demand*, and nothing is pushed whole). A continuation after a runtime replacement
        reaches a file this way and holds nothing durable of its own: the grant is the host's link
        row, the bytes are the host's store, and the replacement runtime brings neither.

        Authorization is unchanged by the streaming: the link (``core/conversation_blobs`` with
        ``link=True``) is written by the host when it stores a blob for a conversation, and is the
        only grant that counts. A ref appearing in a message body, an attachment url or a tool
        result grants nothing, which is what stops a model from being talked into reading another
        conversation's file by quoting its ref — and what makes a *forged* ref a plain
        ``not_found``, refused before the store is asked anything.
        """
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        self._require_ref(ref)
        files = self._require_files()
        self._require_link(scope, ref)
        return files.open(ref, tenant_id=scope.tenant)

    def files_get(self, ref: str) -> FileBytes:
        """The same read, materialised — for a caller that wants the file in one piece."""
        started = time.perf_counter()
        opened = self.files_open(ref)
        data = opened.read()
        host_metrics().read_served("files.get", seconds=time.perf_counter() - started, rows=1, byte_size=len(data))
        return FileBytes(ref=opened.ref, media_type=opened.media_type, data=data)

    def files_put(self, data: bytes, media_type: str) -> str:
        """Store bytes under this run and link them to this conversation — the whole-file form of
        :meth:`files_put_stream`, for a caller that already holds the file."""
        return self.files_put_stream(data, media_type)

    def files_put_stream(self, chunks: Iterable[bytes] | bytes, media_type: str) -> str:
        """Store an arriving file under this run and link it to this conversation, in one operation.

        Stored and linked together: a blob a runtime uploaded but that no conversation points at
        is unreachable and uncollectable, so the link is not a second call the runtime could
        forget to make. The link records the run as the file's origin
        (:data:`~rb2.history.blobs.ORIGIN_GENERATED`) — provenance for the console and for
        erasure reporting, never authorization, which stays the ``link`` flag alone.

        ``chunks`` is consumed as it arrives and refused at the host's cap while it is being
        consumed, so an oversized upload never has to be held whole before it can be rejected.
        The content rules are the host's :class:`~rb2.host.files.FilePolicy` — the same
        judgement a user's upload passes at the request gate, applied to a runtime's file.
        """
        scope, _ = self._authority.revalidate(self._token, required=Permission.WRITE)
        files = self._require_files()
        stored = files.store_file(chunks, media_type, tenant_id=scope.tenant)
        self._link(scope, stored.ref, origin=ORIGIN_GENERATED)
        return stored.ref

    def files_reference(self, ref: str) -> str:
        """Link a blob this conversation already owns, again — the idempotent re-attach a resumed
        run makes. It is not a way to *acquire* one: a ref with no existing link to this
        conversation is :class:`~rb2.host.errors.NotFound`, never a new grant."""
        scope, _ = self._authority.revalidate(self._token, required=Permission.WRITE)
        self._require_ref(ref)
        self._require_link(scope, ref)
        self._link(scope, ref)
        return ref

    # -- writes through the host's own pipelines -------------------------------------------------

    def checkpoint(self, entries: list) -> int:
        """Stage SDK checkpoint data under this run's fence (ADR 0127 §4 step 4, T10).

        Staged, not written: the entries are reachable to this run and to the commit that may
        promote them, and to nothing else. The count returned is how many rows *landed* — fewer
        than were submitted means the fence already held them, which is the SDK re-sending entries
        it has handed over before and is not an error.
        """
        scope, _ = self._authority.revalidate(self._token, required=Permission.WRITE)
        if not isinstance(entries, list):
            raise BadRequest
        writer = self._authority.checkpoints
        if writer is None:
            raise UnsupportedOperation
        return writer(scope, entries)

    def checkpoint_load(self, kind: str, key: dict | None = None) -> list:
        """This run's view of one SDK checkpoint stream: committed state, then its staged tail.

        The read that makes a resume work. An SDK re-reading what it has written during the turn
        gets its own appends back; a *later* run gets only what the host committed, because the
        fence it holds is a different one.
        """
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        if not isinstance(kind, str) or (key is not None and not isinstance(key, dict)):
            raise BadRequest
        reader = self._require_checkpoint_reader()
        return reader.load(scope, kind, key)

    def checkpoint_subkeys(self, kind: str, key: dict | None = None) -> list[str]:
        """The stream's subkeys — the subagent transcripts a resume must materialize too."""
        scope, _ = self._authority.revalidate(self._token, required=Permission.READ)
        if not isinstance(kind, str) or (key is not None and not isinstance(key, dict)):
            raise BadRequest
        reader = self._require_checkpoint_reader()
        return reader.subkeys(scope, kind, key)

    def _require_checkpoint_reader(self) -> CheckpointReader:
        writer = self._authority.checkpoints
        if writer is None or not hasattr(writer, "load") or not hasattr(writer, "subkeys"):
            raise UnsupportedOperation
        return writer  # type: ignore[return-value]

    def commit(self, record: dict, *, commit_id: str | None = None) -> CommitOutcome:
        """Hand the prepared turn record to the host (ADR 0127 §4 step 5).

        The id is bound to the payload's digest here, whether the runtime minted one or not:
        an absent ``commit_id`` is derived, and a supplied one is checked against the digest by
        :func:`~rb2.history.host_schema.commit_once`. A retry of the same record under the same
        id is answered from the record and writes nothing; the same id over a *different* record
        is :class:`~rb2.host.errors.CommitConflict` and is never retried.
        """
        # T20: one commit, one observation, taken on every path out of this method — including
        # the ones that write nothing. The phases are timed apart (``prepare`` may call a key
        # service, ``write`` holds the writer) and the durable outcome is the label, so "commits
        # are slow" and "commits are being refused" are never the same series.
        metrics = host_metrics()
        started = time.perf_counter()
        scope, _ = self._authority.revalidate(self._token, required=Permission.WRITE)
        if not isinstance(record, dict):
            raise BadRequest
        pipeline = self._authority.commit_pipeline
        if pipeline is None:
            metrics.commit_finished(outcome="unsupported", seconds=time.perf_counter() - started)
            raise UnsupportedOperation
        digest = hs.payload_digest(record)
        identifier = commit_id or hs.derive_commit_id(scope.run_id, digest)
        if not isinstance(identifier, str) or not identifier:
            raise BadRequest
        # Status before retry (ADR 0127 §4 step 6). A runtime that lost the acknowledgement presents
        # the same record again, and a decided commit is answered from its own row — before the
        # preparation below runs, so a retry never re-redacts, re-asks the persistence policy or
        # re-does whatever external work that policy involves. ``commit_once`` checks the binding
        # again inside the transaction, so this is the cheap answer, not the guarantee.
        with self._authority.db.read() as view:
            already = hs.commit_status_in(view, scope.run_id, identifier)
        if already is not None:
            if already.digest != digest:
                metrics.commit_finished(
                    outcome="conflict", reason="commit_conflict", seconds=time.perf_counter() - started
                )
                raise CommitConflict
            metrics.commit_retried(already.status)
            return CommitOutcome.of(already)
        prepared: object = record
        prepare = getattr(pipeline, "prepare", None)
        if prepare is not None:
            # Phase one, with nothing open: redaction, the persistence policy, and every refusal
            # that can be decided from the record alone. A refusal here is recorded durably in its
            # own transaction — the same answer ``commit_once`` would have recorded for a refusal
            # raised inside the turn's, so the two phases cannot disagree about what happened.
            try:
                with metrics.commit_phase("prepare"):
                    prepared = prepare(scope, record)
            except hs.CommitRefused as refusal:
                recorded = hs.record_commit_failure(
                    self._authority.db,
                    scope.run_id,
                    identifier,
                    digest,
                    hs.COMMIT_REFUSED,
                    {"reason": refusal.reason, **refusal.outcome},
                )
                if recorded is not None:
                    metrics.commit_finished(
                        outcome="refused", reason=_commit_reason(refusal.reason), seconds=time.perf_counter() - started
                    )
                    return CommitOutcome.of(recorded)
                # Even the refusal could not be written (the store is down, the claim is gone). The
                # durable status is ``unknown``, so that is what the runtime is told: anything else
                # would be a decision the host cannot stand behind when the same id is looked up
                # again, and ``unknown`` is precisely the answer that means "ask, then retry".
                logger.warning(
                    "commit %s of run %s was refused but the outcome could not be recorded", identifier, scope.run_id
                )
                metrics.commit_finished(
                    outcome="unknown", reason="store_failure", seconds=time.perf_counter() - started
                )
                return CommitOutcome(commit_id=identifier, status=hs.COMMIT_UNKNOWN, digest=digest)
        write_started = time.perf_counter()
        try:
            decided = hs.commit_once(
                self._authority.db,
                run_id=scope.run_id,
                commit_id=identifier,
                digest=digest,
                body=lambda txn: pipeline(txn, scope, prepared),
                module_id=CORE.module_id,
                context=Context(scope.tenant, scope.conversation_id, kind="turn"),
            )
        except hs.CommitMismatch as exc:
            metrics.commit_finished(outcome="conflict", reason="commit_conflict", seconds=time.perf_counter() - started)
            metrics.commit_finished(outcome="conflict", seconds=time.perf_counter() - write_started, phase="write")
            raise CommitConflict from exc
        except hs.RunNotAdmitted as exc:
            # Refused *inside* the transaction, which decided nothing: the run was released,
            # revoked or fenced to another generation while the turn was being written. The status
            # stays ``unknown`` on purpose — this run may not record an outcome any more.
            metrics.commit_finished(outcome="revoked", reason="stale_generation", seconds=time.perf_counter() - started)
            metrics.commit_finished(outcome="revoked", seconds=time.perf_counter() - write_started, phase="write")
            raise CapabilityRevoked from exc
        outcome = CommitOutcome.of(decided)
        # The write phase carries the *durable* status, so a transaction that ran fast and
        # recorded ``failed`` is not filed beside the ones that committed.
        metrics.commit_finished(outcome=decided.status, seconds=time.perf_counter() - write_started, phase="write")
        metrics.commit_finished(
            outcome=decided.status,
            reason=_commit_reason((decided.outcome or {}).get("reason")),
            seconds=time.perf_counter() - started,
            events=_event_count(decided.outcome),
        )
        return outcome

    def emit(self, event: dict) -> None:
        """Stream one wire event to the client through the host (T14 installs the channel)."""
        scope, _ = self._authority.revalidate(self._token, required=Permission.WRITE)
        if not isinstance(event, dict):
            raise BadRequest
        emitter = self._authority.emitter
        if emitter is None:
            raise UnsupportedOperation
        emitter(scope, event)

    # -- internals -------------------------------------------------------------------------------

    def _page_size(self, limit: int | None) -> int:
        if limit is None:
            return min(DEFAULT_PAGE_SIZE, self._authority.max_page_size)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise BadRequest
        return min(limit, self._authority.max_page_size)

    def _require_files(self) -> HostFileService:
        files = self._authority.files
        if files is None:
            raise UnsupportedOperation
        return files

    def _require_link(self, scope: SessionScope, ref: str) -> dict:
        """The server-written grant for *this* conversation, or :class:`NotFound`.

        Read before the store is touched, so an unauthorized or forged ref is refused without the
        host having looked anything up on the caller's behalf — and answered identically whether
        the blob exists elsewhere or not at all.
        """
        with self._authority.db.read() as view:
            link = view.get(CONVERSATION_BLOBS, (scope.tenant, scope.conversation_id, ref))
        if link is None or not link.get("link"):
            raise NotFound
        return link

    @staticmethod
    def _require_ref(ref: str) -> None:
        if not isinstance(ref, str) or not is_blob_ref(ref):
            raise BadRequest

    def _link(self, scope: SessionScope, ref: str, *, origin: str | None = None) -> None:
        """The server-written grant, in its own short transaction, with the run re-checked *inside*
        it.

        Revalidating before the transaction is not enough to close the erasure race: erasure
        revokes the conversation's runs and deletes its rows, and a link written between the check
        and the commit would outlive the conversation it points into. Re-reading the revocation
        under the same transaction that writes the link makes the pair atomic — which is the same
        guarantee :func:`~rb2.history.host_schema.commit_once` gives the turn, arrived at the
        same way.
        """
        with self._authority.db.write_sync(
            CORE.module_id, replicate=Context(scope.tenant, scope.conversation_id)
        ) as txn:
            try:
                hs.run_is_live_in(txn, scope.run_id)
            except hs.RunNotAdmitted as exc:
                raise CapabilityRevoked from exc
            row = txn.get(CONVERSATIONS, (scope.tenant, scope.conversation_id))
            if row is not None and row.get("status") == "deleted":
                raise ConversationErased
            record_blob_refs(
                txn,
                scope.tenant,
                scope.conversation_id,
                [ref],
                link=True,
                origin=origin,
                run_id=scope.run_id,
            )
