"""The fenced SDK checkpoint lifecycle: staged → promoted, or staged → discarded (ADR 0127 §0.8).

A turn's durable history is written once, by the host, in one transaction (T09). A turn's *SDK
state* is not: the Claude Agent SDK mirrors transcript entries as it produces them, and a long
journalled run may park the memory it has built so far. That mid-run state has to be somewhere a
resume can find it, and must not be anywhere a history reader, a later run or an unrelated
conversation can find it — an unfinished turn is not a committed one, and this module is what
keeps the two from ever being confused.

**The fence.** Every staged row is keyed under ``(run_id, generation)``
(:mod:`rb2.history.checkpoints`). That is a key, not a check: a runtime replaced mid-turn
cannot stage under, read or discard its predecessor's fence, because the capability it holds
names the predecessor's generation and
:func:`~rb2.history.host_schema.revoke_replaced_generations_in` has already revoked it — the
append answers ``stale_generation``, which agent-image v2 requires the runtime to *exit* on. A
child task that outlives its producer is the same case one step later: it presents the released
run's capability, :func:`~rb2.history.host_schema.run_is_live_in` refuses it, and it gets
``capability_revoked``. Both are re-decided inside the staging transaction, not only at the door.

**The lifecycle, per adapter.** ADR 0127 §4 names four ends for a run and leaves what each does
with staged state to the adapter. That declaration is :class:`CheckpointPolicy`, one per kind:

============== ============== ============== ============== ==============
kind           commit         cancelled      failed/refused abandoned
============== ============== ============== ============== ==============
claude_session promote        promote        discard        discard
journal        discard        discard        discard        discard
============== ============== ============== ============== ==============

*Why those.* The Claude transcript is **continuation state, not history** — its durable table is
what ``options.resume`` materialises, and the SDK's own semantics is that a cancelled run's
transcript survives for the next one, which is what ADR 0127 means by "the Claude session mirror
keeps them for resume". A commit therefore promotes it in the commit's own transaction, and a
cancellation promotes it on cleanup. A commit the host **refused or failed** is the opposite case:
the turn was not saved, and leaving the transcript behind would feed the next run a turn the
record does not contain — precisely the compensating cleanup the in-process runtime already
performs when it drops a turn, at a finer grain (this run's entries, not the whole session). An
**abandoned** run — a runtime that died without deciding anything — is treated as that same
not-saved case rather than as a cancellation, because nothing acknowledged its prefix.

The journalled adapters discard at every end, commit included, and that is not an oversight: the
commit record carries the turn's *final* memory and :class:`~rb2.host.commit_pipeline.
HostCommitPipeline` writes it into the journal inside the very same transaction. Promoting the
staged chunks as well would append the same items twice. Staged journal chunks exist so a resume
*within the run* can read what the run has already built, and for nothing else.

**How promotion joins the commit.** :class:`CheckpointCommitPipeline` wraps the host's commit
pipeline rather than reaching into it: it delegates ``prepare`` and ``__call__`` and, still inside
``commit_once``'s single transaction, applies each kind's commit disposition. So a turn's history
and its promoted checkpoints land together or not at all, and :mod:`rb2.host.commit_pipeline`
needs no seam of its own.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from rb2.db import Context, Database, ReadView, WriteView

from rb2.core.session_store import (
    CLAUDE_SESSION_KIND,
    append_session_entries_in,
    session_entries_in,
    session_stream_key,
    session_subpaths_in,
)
from rb2.history import checkpoints as cp
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history.memory_journal import MemoryJournalStore, fold_chunks
from rb2.history.tables import CORE

from .capability import SessionScope
from .errors import BadRequest, CapabilityRevoked, PayloadTooLarge, StaleGeneration

logger = logging.getLogger("host.checkpoints")

#: The journalled adapters' kind: one serialized JSON-array chunk of the conversation's SDK wire
#: format, the same shape ``core/memory_journal`` stores.
JOURNAL_KIND = "journal"

KINDS = (CLAUDE_SESSION_KIND, JOURNAL_KIND)

#: Entries per ``checkpoint`` call, and rows per fence. Both refuse rather than truncate: a
#: half-staged append would be a transcript with a hole in it, which is worse than a refused one.
#: The per-fence bound is what stops a runaway runtime from turning one turn's mid-run state into
#: an unbounded table the cleanup then has to walk.
MAX_ENTRIES_PER_CALL = 5_000
MAX_STAGED_PER_FENCE = 200_000

#: Keys a staged entry may not assert. Identity comes from the capability's scope and the admitted
#: run record; a runtime that could name its own tenant or run could stage into another fence.
#: Refused, not ignored — dropping an asserted key would let a runtime believe it wrote elsewhere.
RESERVED_ENTRY_KEYS = frozenset(
    {"tenant", "tenant_id", "conversation_id", "run_id", "generation", "principal", "project", "revision"}
)

# Lifecycle ends (ADR 0127 §4). ``COMMITTED`` is decided inside the commit transaction; the other
# three are decided by the host at release, or by the sweep for a run nobody released.
COMMITTED = "committed"
CANCELLED = "cancelled"
FAILED = "failed"
ABANDONED = "abandoned"
REASONS = (COMMITTED, CANCELLED, FAILED, ABANDONED)

PROMOTE = "promote"
DISCARD = "discard"


@dataclass(frozen=True)
class CheckpointPolicy:
    """What one adapter kind's staged rows become at each end of a run.

    A policy is *declared*, never inferred: an adapter that says nothing gets no kind, and a kind
    with no policy is refused at staging time rather than silently defaulting to one of the two
    answers that matter most when a turn goes wrong.
    """

    on_commit: str = PROMOTE
    on_cancelled: str = DISCARD
    on_failed: str = DISCARD
    on_abandoned: str = DISCARD

    def disposition(self, reason: str) -> str:
        if reason == COMMITTED:
            return self.on_commit
        if reason == CANCELLED:
            return self.on_cancelled
        if reason == FAILED:
            return self.on_failed
        if reason == ABANDONED:
            return self.on_abandoned
        raise ValueError(f"reason must be one of {REASONS}, got {reason!r}")


#: The shipped declarations. See the module docstring for why each cell is what it is.
DEFAULT_POLICIES: dict[str, CheckpointPolicy] = {
    CLAUDE_SESSION_KIND: CheckpointPolicy(
        on_commit=PROMOTE, on_cancelled=PROMOTE, on_failed=DISCARD, on_abandoned=DISCARD
    ),
    JOURNAL_KIND: CheckpointPolicy(on_commit=DISCARD, on_cancelled=DISCARD, on_failed=DISCARD, on_abandoned=DISCARD),
}


def _claude_subkey(key: dict[str, Any]) -> str:
    """``(session_id, project_key, subpath)`` as one string — the dedup scope of a staged entry.

    JSON rather than a delimiter join: a session id or a subagent subpath is SDK-supplied text,
    and a separator that can appear inside a component is a way to make two streams collide.
    """
    return json.dumps(list(session_stream_key(key)), separators=(",", ":"))


def _parsed(scope: SessionScope, entries: list) -> list[cp.StagedEntry]:
    """The wire entries a runtime submitted, as staged rows. Refuses anything it cannot place.

    The wire shape is one dict per entry:

    * ``{"kind": "claude_session", "key": {"session_id", "project_key", "subpath"?},
      "entry": {...}}`` — ``entry`` is opaque pass-through JSON, exactly as the SDK's session
      store contract has it, and its ``uuid`` (when present) is the dedup identity;
    * ``{"kind": "journal", "payload": "<base64 of a JSON array>", "journal_kind":
      "entry"|"checkpoint", "sdk"?, "sdk_version"?, "uuid"?}``.
    """
    if not isinstance(entries, list):
        raise BadRequest
    if len(entries) > MAX_ENTRIES_PER_CALL:
        raise PayloadTooLarge
    out: list[cp.StagedEntry] = []
    for item in entries:
        if not isinstance(item, dict):
            raise BadRequest
        if RESERVED_ENTRY_KEYS & set(item):
            raise BadRequest
        kind = item.get("kind")
        if kind == CLAUDE_SESSION_KIND:
            key = item.get("key")
            entry = item.get("entry")
            if not isinstance(key, dict) or not isinstance(entry, dict):
                raise BadRequest
            if not key.get("session_id") or not key.get("project_key"):
                raise BadRequest
            uuid = entry.get("uuid")
            out.append(
                cp.StagedEntry(
                    kind=CLAUDE_SESSION_KIND,
                    subkey=_claude_subkey(key),
                    key={
                        "session_id": str(key["session_id"]),
                        "project_key": str(key["project_key"]),
                        "subpath": str(key.get("subpath") or ""),
                    },
                    entry=entry,
                    entry_uuid=None if uuid is None else str(uuid),
                )
            )
        elif kind == JOURNAL_KIND:
            payload = item.get("payload")
            journal_kind = item.get("journal_kind", "entry")
            if not isinstance(payload, str) or journal_kind not in ("entry", "checkpoint"):
                raise BadRequest
            try:
                raw = base64.b64decode(payload, validate=True)
                json.loads(raw)  # a chunk that is not a JSON array corrupts every later fold
            except (ValueError, TypeError) as exc:
                raise BadRequest from exc
            uuid = item.get("uuid")
            out.append(
                cp.StagedEntry(
                    kind=JOURNAL_KIND,
                    subkey=JOURNAL_KIND,
                    key={},
                    payload=raw,
                    entry_uuid=None if uuid is None else str(uuid),
                    meta={
                        "journal_kind": journal_kind,
                        "sdk": item.get("sdk"),
                        "sdk_version": item.get("sdk_version"),
                    },
                )
            )
        else:
            raise BadRequest
    return out


class HostCheckpoints:
    """The host's checkpoint service: T08's ``CheckpointWriter``, its reader, and the cleanup.

    Constructed once beside the database in the host lifespan and passed as
    ``SessionAuthority(checkpoints=...)``. It holds the :class:`~rb2.db.Database`, which is the
    whole point — a runtime reaches it only through the capability-gated operations.

    ``policies`` overrides the shipped :data:`DEFAULT_POLICIES` per kind; a deployment whose
    adapter wants a cancelled journalled run's chunks kept says so here, in one place, instead of
    in the middle of a commit path.
    """

    def __init__(
        self,
        db: Database,
        *,
        journal: MemoryJournalStore | None = None,
        policies: dict[str, CheckpointPolicy] | None = None,
        clock: Callable[[], datetime] = hs.now_utc,
    ) -> None:
        self.db = db
        self.journal = journal or MemoryJournalStore(db)
        self.policies = {**DEFAULT_POLICIES, **(policies or {})}
        self.clock = clock

    def _core_write(self, tenant: str, conversation_id: str):
        """A ``core``-scoped write transaction naming the conversation (ADR 0033), for the paths
        that promote into ``core`` tables."""
        return self.db.write_sync(CORE.module_id, replicate=Context(tenant, conversation_id))

    # -- the writer seam -------------------------------------------------------------------------

    def __call__(self, scope: SessionScope, entries: list) -> int:
        """Stage entries under the capability's fence; returns how many rows landed.

        Fewer than were submitted means the runtime re-sent entries this fence already holds —
        the SDK does that routinely, and the first copy is authoritative.
        """
        return self.stage(scope, entries)

    def stage(self, scope: SessionScope, entries: list) -> int:
        parsed = _parsed(scope, entries)
        for entry in parsed:
            if entry.kind not in self.policies:
                raise BadRequest  # an undeclared kind has no cleanup; refuse it before it exists
        if not parsed:
            return 0
        # The host namespace, not ``core``: staging writes host rows only, and scoping the
        # transaction to them is the guard that keeps it that way.
        with self.db.write_sync(hs.HOST.module_id, replicate=Context(scope.tenant, scope.conversation_id)) as txn:
            return self._stage_in(txn, scope, parsed)

    def _stage_in(self, txn: WriteView, scope: SessionScope, parsed: list[cp.StagedEntry]) -> int:
        """The staging body, with the fence re-decided inside the transaction.

        Revalidation at the door is not enough for a write: a runtime replaced, a run released or
        a conversation erased between the check and the append would otherwise leave rows under a
        fence nobody will ever clean up, on behalf of a runtime the host has already stopped
        honouring.
        """
        self._fenced(txn, scope)
        host = hs.host_scoped(txn)
        if cp.staged_count_in(host, scope.run_id, scope.generation) + len(parsed) > MAX_STAGED_PER_FENCE:
            raise PayloadTooLarge
        return cp.stage_in(
            txn,
            run_id=scope.run_id,
            generation=scope.generation,
            tenant=scope.tenant,
            conversation_id=scope.conversation_id,
            entries=parsed,
            staged_at=self.clock(),
        )

    def _fenced(self, view: ReadView, scope: SessionScope) -> hs.RunRecord:
        """The run behind the capability, or the refusal that says which fence broke.

        A replaced generation is ``stale_generation`` and everything else is
        ``capability_revoked``, because agent-image v2 makes the two mean different things to a
        runtime: exit, versus stop writing and report.
        """
        try:
            run = hs.run_is_live_in(view, scope.run_id)
        except hs.RunNotAdmitted as exc:
            revocation = hs.revocation_in(view, scope.run_id)
            if revocation is not None and revocation.reason == hs.REVOKED_REPLACED:
                raise StaleGeneration from exc
            raise CapabilityRevoked from exc
        if run.generation != scope.generation:
            raise StaleGeneration
        return run

    # -- the reader ------------------------------------------------------------------------------

    def load(self, scope: SessionScope, kind: str, key: dict | None = None) -> list:
        """What the run's SDK should see: the committed state, then this run's staged tail.

        For ``claude_session`` that is the conversation's durable transcript of the named stream
        followed by the entries this run has staged for it — the same list
        :class:`~rb2.core.session_store.RedbSessionStore` would have returned before the host
        owned the write, which is what makes a resume *inside the run* behave identically.

        For ``journal`` it is the folded memory: the conversation's committed journal with this
        run's staged chunks concatenated after it.

        A later run sees none of the staged tail, because it holds a different fence. That is the
        whole guarantee: unfinished state is visible to the run that produced it and to nothing
        else.
        """
        if kind not in self.policies:
            raise BadRequest
        key = dict(key or {})
        with self.db.read() as view:
            self._fenced(view, scope)
            if kind == CLAUDE_SESSION_KIND:
                if not key.get("session_id") or not key.get("project_key"):
                    raise BadRequest
                committed = session_entries_in(view, scope.tenant, key)
                staged = cp.staged_in(view, scope.run_id, scope.generation, kind=kind, subkey=_claude_subkey(key))
                return [*committed, *(e.entry for e in staged if e.entry is not None)]
            folded = self.journal.materialize(scope.tenant, scope.conversation_id)
            chunks = [folded[0]] if folded is not None else []
            chunks += [
                e.payload
                for e in cp.staged_in(view, scope.run_id, scope.generation, kind=JOURNAL_KIND)
                if e.payload is not None
            ]
            return [] if not chunks else json.loads(fold_chunks(chunks))

    def subkeys(self, scope: SessionScope, kind: str, key: dict | None = None) -> list[str]:
        """The subagent streams of a session, committed and staged — ``SessionStore.list_subkeys``.

        A subagent's transcript is its own stream under the producing run's fence, so a child task
        that is still inside its producer's run is enumerated here exactly like the main
        transcript. One that outlives the run is not: its appends were refused, so there is no
        stream to enumerate.
        """
        if kind != CLAUDE_SESSION_KIND:
            raise BadRequest
        key = dict(key or {})
        if not key.get("session_id") or not key.get("project_key"):
            raise BadRequest
        session, project, _ = session_stream_key(key)
        with self.db.read() as view:
            self._fenced(view, scope)
            found = set(session_subpaths_in(view, scope.tenant, key))
            for entry in cp.staged_in(view, scope.run_id, scope.generation, kind=CLAUDE_SESSION_KIND):
                if entry.key.get("session_id") == session and entry.key.get("project_key") == project:
                    subpath = entry.key.get("subpath") or ""
                    if subpath:
                        found.add(subpath)
        return sorted(found)

    # -- the ends of a run -----------------------------------------------------------------------

    def promote_in(self, txn: WriteView, scope: SessionScope) -> dict[str, int]:
        """Apply every kind's ``on_commit`` disposition inside the commit's own transaction.

        Called by :class:`CheckpointCommitPipeline` after the turn is written and before
        ``commit_once`` records the ``committed`` row, so all three are one transaction. The fence
        is *not* re-checked here: ``commit_once`` already refused a commit whose run is not live,
        and re-deciding it would be a second answer to a question the commit has settled.
        """
        return self._settle_in(txn, scope.run_id, scope.generation, scope.tenant, scope.conversation_id, COMMITTED)

    def settle(self, run_id: str, *, reason: str, generation: int | None = None) -> dict[str, int]:
        """Apply the dispositions for a run that ended **without** a commit — step 6's cleanup.

        The host calls this at release with :data:`CANCELLED` for a client-cancelled turn and
        :data:`FAILED` for a refused or failed commit; :meth:`sweep` calls it with
        :data:`ABANDONED` for a fence whose run nobody released. Idempotent: a fence with no rows
        left settles to zeroes.

        ``generation`` defaults to the run record's, which is the fence a live or released run
        wrote under. A run whose record is gone entirely has no scope to promote into and its
        fence is discarded.
        """
        if reason not in REASONS:
            raise ValueError(f"reason must be one of {REASONS}, got {reason!r}")
        with self.db.read() as view:
            run = hs.run_in(view, run_id)
        if run is None:
            return self._discard_orphan(run_id, generation)
        fence = run.generation if generation is None else generation
        # ``core`` here, unlike staging: a promotion writes ``core/claude_sessions`` and the
        # journal, and reaches the host rows through :func:`~rb2.history.host_schema.host_scoped`.
        with self._core_write(run.tenant, run.conversation_id) as txn:
            return self._settle_in(txn, run_id, fence, run.tenant, run.conversation_id, reason)

    def _settle_in(
        self, txn: WriteView, run_id: str, generation: int, tenant: str, conversation_id: str, reason: str
    ) -> dict[str, int]:
        host = hs.host_scoped(txn)
        staged = cp.staged_in(host, run_id, generation)
        counts = {"promoted": 0, "discarded": 0}
        if not staged:
            cp.forget_fence_in(txn, run_id, generation, tenant=tenant, conversation_id=conversation_id)
            return counts
        # Grouped by kind and replayed in `seq` order within each: promotion must reproduce the
        # order the SDK produced, and `staged_in` is already sorted by the fence's global seq.
        by_kind: dict[str, list[cp.StagedEntry]] = {}
        for entry in staged:
            by_kind.setdefault(entry.kind, []).append(entry)
        for kind, entries in by_kind.items():
            policy = self.policies.get(kind)
            if policy is None:
                # A kind staged by a build that declared it and removed by the one cleaning up.
                # Discarding is the conservative answer: nothing knows what promoting it means.
                logger.warning(
                    "discarding %d staged %r rows of run %s: no policy declares them", len(entries), kind, run_id
                )
                counts["discarded"] += len(entries)
                continue
            if policy.disposition(reason) == PROMOTE:
                counts["promoted"] += self._promote_kind(txn, kind, tenant, conversation_id, entries)
            else:
                counts["discarded"] += len(entries)
        cp.discard_in(txn, run_id, generation, tenant=tenant, conversation_id=conversation_id)
        return counts

    def _promote_kind(
        self, txn: WriteView, kind: str, tenant: str, conversation_id: str, entries: list[cp.StagedEntry]
    ) -> int:
        if kind == CLAUDE_SESSION_KIND:
            written = 0
            # One append call per contiguous run of the same stream, so the shared body allocates
            # `entry_seq` once per batch and the interleaving across streams is preserved. The
            # durable uuid index dedups again on the way in, which is what makes promoting a fence
            # whose entries partly landed already (a retried commit) safe.
            for key, batch in _batched_by_stream(entries):
                written += append_session_entries_in(
                    txn, tenant, conversation_id, key, [e.entry for e in batch if e.entry is not None]
                )
            return written
        if kind == JOURNAL_KIND:
            written = 0
            for entry in entries:
                if entry.payload is None:
                    continue
                meta = entry.meta
                append = (
                    self.journal.append_checkpoint
                    if meta.get("journal_kind") == "checkpoint"
                    else self.journal.append_entry
                )
                append(tenant, conversation_id, entry.payload, meta.get("sdk"), meta.get("sdk_version"), txn=txn)
                written += 1
            return written
        raise ValueError(f"no promotion is defined for checkpoint kind {kind!r}")  # pragma: no cover

    def _discard_orphan(self, run_id: str, generation: int | None) -> dict[str, int]:
        """A fence whose run record is gone. Nothing can be promoted — the tenant, conversation and
        ownership that a promotion writes under are exactly what the record held."""
        with self.db.read() as view:
            fences = [
                (tenant, conversation_id, gen)
                for tenant, conversation_id, rid, gen, _ in cp.all_fences_in(view)
                if rid == run_id and (generation is None or gen == generation)
            ]
        discarded = 0
        for tenant, conversation_id, gen in fences:
            with self.db.write_sync(hs.HOST.module_id, replicate=Context(tenant, conversation_id)) as txn:
                discarded += cp.discard_in(txn, run_id, gen, tenant=tenant, conversation_id=conversation_id)
        return {"promoted": 0, "discarded": discarded}

    def sweep(self, *, older_than_seconds: float = 3600.0) -> dict[str, int]:
        """Settle the fences of runs nobody released — the host's abandoned-run cleanup.

        A fence is swept when its run is no longer live (released, revoked, or a record that is
        gone) or when it has been sitting untouched for longer than ``older_than_seconds`` with no
        live run behind it. A fence whose run is still active is never swept, however old: a long
        turn is not an abandoned one, and the only thing distinguishing them is the run record.

        Runs on the host's maintenance schedule and at claim release (ADR 0127 §4: "the host's
        cleanup, which runs on claim release"). Returns ``{"fences", "promoted", "discarded"}``.
        """
        cutoff = self.clock() - timedelta(seconds=older_than_seconds)
        with self.db.read() as view:
            candidates = []
            for tenant, conversation_id, run_id, generation, staged_at in cp.all_fences_in(view):
                run = hs.run_in(view, run_id)
                live = run is not None and run.status == hs.RUN_ACTIVE and hs.revocation_in(view, run_id) is None
                if live and run is not None and run.generation == generation:
                    continue  # the turn is still running
                if live and (staged_at is None or staged_at > cutoff):
                    continue  # a fence of an older generation of a live run: give the fence its age
                candidates.append((tenant, conversation_id, run_id, generation))
        report = {"fences": 0, "promoted": 0, "discarded": 0}
        for tenant, conversation_id, run_id, generation in candidates:
            counts = self.settle(run_id, reason=ABANDONED, generation=generation)
            report["fences"] += 1
            report["promoted"] += counts["promoted"]
            report["discarded"] += counts["discarded"]
        return report


def _batched_by_stream(entries: list[cp.StagedEntry]) -> list[tuple[dict, list[cp.StagedEntry]]]:
    """Consecutive entries of the same stream, in fence order — see :meth:`_promote_kind`."""
    batches: list[tuple[dict, list[cp.StagedEntry]]] = []
    for entry in entries:
        if batches and batches[-1][0] == entry.key:
            batches[-1][1].append(entry)
        else:
            batches.append((entry.key, [entry]))
    return batches


class CheckpointCommitPipeline:
    """A commit pipeline that also promotes the turn's staged checkpoints, in one transaction.

    Composition rather than a seam inside :mod:`rb2.host.commit_pipeline`: the host lifespan
    builds its :class:`~rb2.host.commit_pipeline.HostCommitPipeline` as it always did and wraps
    it here, so the commit's two phases, its refusal vocabulary and its outcome dict are unchanged
    and promotion is visibly the outer step.

    Order matters and is deliberate. The turn is written first, then the checkpoints are promoted,
    then ``commit_once`` records the ``committed`` row — all inside its transaction. A refusal or
    a store failure in either step rolls the whole thing back, which leaves the fence *staged*:
    the run's outcome is then ``refused`` or ``failed``, and the host's release settles the fence
    under that reason (:data:`FAILED`), so a turn the host did not save never leaves promoted
    continuation state behind.
    """

    def __init__(self, inner: Any, checkpoints: HostCheckpoints) -> None:
        self.inner = inner
        self.checkpoints = checkpoints

    def prepare(self, scope: SessionScope, record: dict) -> Any:
        """Phase one, delegated untouched — there is nothing about checkpoints to prepare, and a
        pipeline without a ``prepare`` of its own must not grow one here."""
        prepare = getattr(self.inner, "prepare", None)
        if prepare is None:
            return record
        return prepare(scope, record)

    def __call__(self, txn: WriteView, scope: SessionScope, prepared: Any) -> dict | None:
        outcome = self.inner(txn, scope, prepared) or {}
        promoted = self.checkpoints.promote_in(txn, scope)
        return {**outcome, "checkpoints": promoted}


def released_reason(status: str) -> str:
    """The cleanup reason for a run whose commit ended with ``status``.

    ``committed`` is already settled by the commit transaction, so the caller skips the cleanup
    entirely; a run that reached no commit at all is a cancellation, and a ``refused`` or
    ``failed`` one is :data:`FAILED`. Named here so the host's release step has one answer to
    consult rather than a conditional it re-derives.
    """
    if status == hs.COMMIT_COMMITTED:
        return COMMITTED
    if status in (hs.COMMIT_REFUSED, hs.COMMIT_FAILED):
        return FAILED
    return CANCELLED


__all__ = [
    "ABANDONED",
    "CANCELLED",
    "CLAUDE_SESSION_KIND",
    "COMMITTED",
    "DEFAULT_POLICIES",
    "DISCARD",
    "FAILED",
    "JOURNAL_KIND",
    "KINDS",
    "PROMOTE",
    "CheckpointCommitPipeline",
    "CheckpointPolicy",
    "HostCheckpoints",
    "released_reason",
]
