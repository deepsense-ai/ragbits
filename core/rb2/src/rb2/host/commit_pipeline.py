"""The host's own commit pipeline: one transaction, one durable outcome (ADR 0127 §4 step 5).

A runtime prepares a turn; it does not persist one. Everything between "the agent stopped
speaking" and "the turn is durable" is host policy and runs here, on the host's side of the
capability boundary:

* **redaction** of the event log on the way in (ADR 0057), outside the transaction because the
  credential scan must not hold redb's process-wide exclusive writer;
* the **persistence policy** (ADR 0083) — the application's chance to transform the turn's content
  before it is written — also outside the transaction, because it may do bounded external work;
* **encryption** of the memory payload through the journal's
  :class:`~rb2.history.memory_journal.PayloadCipher` (ADR 0082), which a runtime holds no key
  for and never sees;
* the **history and continuation writes** and the extension ``in_commit`` hooks, all inside the
  single transaction :func:`~rb2.history.host_schema.commit_once` opens, so the turn, the
  conversation's continuation state, the hooks' policy output and the durable ``committed`` row
  land together or not at all.

**Two phases, and the boundary between them is the transaction.** :meth:`HostCommitPipeline.prepare`
runs first and alone: parse, refuse, redact, ask the policy. :meth:`HostCommitPipeline.__call__` is
the :class:`~rb2.host.session.CommitPipeline` seam and does nothing but write. Nothing in phase
two awaits, calls out, or waits on an agent — the rule that keeps one slow extension from stalling
every conversation in the process is the same rule that keeps a commit from being held open across
a network call.

**Nothing here can report a turn it did not save.** A malformed record, a policy that refuses, a
write permission withdrawn mid-run and a conversation erased mid-run all raise
:class:`~rb2.history.host_schema.CommitRefused` — the transaction rolls back and the outcome is
recorded as ``refused``, which is durable and final. A stale claim (the run released, revoked, or
fenced to an older generation) raises :class:`~rb2.history.host_schema.RunNotAdmitted` *inside*
the transaction, which `commit_once` re-raises without deciding anything: a run that may no longer
write may not record an outcome either, and the status stays ``unknown``. A storage failure is
recorded as ``failed``. The only path to ``committed`` is a transaction that actually committed.

**Lost acknowledgements are answered by status, not by a second write.** The commit id is derived
from the record's digest (:func:`~rb2.history.host_schema.derive_commit_id`), so a runtime that
never heard the answer presents the same id again and is told what already happened —
``commit_status`` first, and the commit path itself short-circuits on a decided record before it
prepares anything.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from ag_ui.core import RunAgentInput

from rb2.core.adapter import (
    AdapterCut,
    AppCut,
    MemoryOutcome,
    MemoryStamp,
    NoMemory,
    NoMemoryReason,
    Rewritten,
    SelfManaged,
    TurnContext,
)
from rb2.core.events import assistant_text_from_events, tool_names_from_events
from rb2.core.persistence import PersistencePolicyError, TurnRecord, journal_turn_memory
from rb2.core.store import AguiStore, Permission, redacted_events
from rb2.db import Database, ReadView, WriteView
from rb2.history import host_schema as hs
from rb2.history.memory_journal import MemoryJournalStore, PayloadCipher
from rb2.history.stores.base import ConversationErasedError, ConversationOwnershipError
from rb2.history.tables import CONVERSATIONS

from .capability import SessionScope
from .observability import host_metrics

logger = logging.getLogger("host.commit")

#: How long one extension's ``in_commit`` hook may hold the turn transaction before it is named in
#: the log. The writer is exclusive and process-wide: a hook over budget delayed every other
#: conversation's commit by that much, and the symptom surfaces nowhere near its cause.
IN_COMMIT_BUDGET_S = 0.5

#: A turn's title is stored bounded; the same clamp the in-process runtime applies.
MAX_TITLE_LENGTH = 200

#: An upper bound on one turn's event log. Not a guess at what is reasonable — a refusal boundary,
#: so a runtime cannot ask the host to write an unbounded transaction.
MAX_TURN_EVENTS = 20_000

#: The conversation lifecycle statuses a turn may leave behind. ``deleted`` is deliberately absent:
#: erasure is a host service, not something a commit may assert.
COMMIT_STATUSES = ("active", "completed", "error", "abandoned")

#: Identity is the host's. A record that tries to name its own tenant, conversation, run, owner or
#: revision is refused rather than quietly ignored: ignoring it would let a runtime believe it had
#: written somewhere it had not.
RESERVED_KEYS = frozenset(
    {
        "tenant",
        "tenant_id",
        "conversation",
        "conversation_id",
        "run_id",
        "project",
        "principal",
        "user_id",
        "owner_user_id",
        "actor_user_id",
        "generation",
        "revision",
        "turn_index",
        "commit_id",
    }
)

#: Every refusal reason this pipeline can record. They land in the durable ``commits`` row's
#: outcome, so they are stable strings an operator and a runtime can both read, and none of them
#: quotes content.
REFUSED_MALFORMED = "malformed_record"
REFUSED_RESERVED_KEY = "identity_is_not_the_runtime_s_to_assert"
REFUSED_TOO_MANY_EVENTS = "too_many_events"
REFUSED_POLICY = "persistence_policy_refused"
REFUSED_PERMISSION = "write_access_revoked"
REFUSED_ERASED = "conversation_erased"
REFUSED_OWNERSHIP = "conversation_belongs_to_another_user"


class PipelineMisuse(RuntimeError):
    """The pipeline was asked to do phase-two work it may only do in phase one.

    Raised rather than silently running a persistence policy inside the open transaction — the one
    thing the two-phase split exists to prevent.
    """


# --- the record a runtime submits ------------------------------------------------------------


def _absent_or(value: Any, default: Any) -> Any:
    """``default`` when the field was not sent, the value itself otherwise.

    Deliberately not ``value or default``: an empty list where a mapping belongs is the wrong type,
    not an absent field, and collapsing the two would let a malformed record through the type check
    below.
    """
    return default if value is None else value


def _b64(raw: str | None, what: str) -> bytes | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise hs.CommitRefused(REFUSED_MALFORMED, field=what)
    try:
        return base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise hs.CommitRefused(REFUSED_MALFORMED, field=what) from exc


def _as64(raw: bytes) -> str:
    return base64.b64encode(bytes(raw)).decode()


@dataclass(frozen=True)
class TurnMemory:
    """What the runtime did with the conversation's memory this turn, on the wire.

    The same five outcomes as :data:`~rb2.core.adapter.MemoryOutcome`, carried as base64 because
    memory payloads are opaque bytes to everything but the adapter that wrote them. ``base_seq`` is
    the journal head the turn loaded at — the host re-reads the head inside the transaction and
    falls back to a checkpoint when a concurrent turn moved it, which is why the runtime has to say
    what it read rather than the host guessing.
    """

    kind: str
    full: bytes | None = None
    entries: tuple[bytes, ...] = ()
    prior: bytes | None = None
    sdk: str | None = None
    version: str | None = None
    session_id: str | None = None
    reason: str | None = None
    base_seq: int | None = None

    KINDS = ("app_cut", "adapter_cut", "rewritten", "self_managed", "none")

    @classmethod
    def from_wire(cls, body: dict) -> TurnMemory:
        if not isinstance(body, dict):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="memory")
        kind = body.get("kind")
        if kind not in cls.KINDS:
            raise hs.CommitRefused(REFUSED_MALFORMED, field="memory.kind")
        entries = body.get("entries") or []
        if not isinstance(entries, list):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="memory.entries")
        base_seq = body.get("base_seq")
        if base_seq is not None and (not isinstance(base_seq, int) or isinstance(base_seq, bool) or base_seq < 0):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="memory.base_seq")
        memory = cls(
            kind=kind,
            full=_b64(body.get("full"), "memory.full"),
            entries=tuple(_b64(entry, "memory.entries") or b"" for entry in entries),
            prior=_b64(body.get("prior"), "memory.prior"),
            sdk=body.get("sdk"),
            version=body.get("version"),
            session_id=body.get("session_id"),
            reason=body.get("reason"),
            base_seq=base_seq,
        )
        memory.outcome()  # refuse a shape the outcome types cannot express, before anything is written
        return memory

    def as_wire(self) -> dict:
        return {
            "kind": self.kind,
            "full": None if self.full is None else _as64(self.full),
            "entries": [_as64(entry) for entry in self.entries],
            "prior": None if self.prior is None else _as64(self.prior),
            "sdk": self.sdk,
            "version": self.version,
            "session_id": self.session_id,
            "reason": self.reason,
            "base_seq": self.base_seq,
        }

    def outcome(self) -> MemoryOutcome:
        """The core's own discriminated outcome — the type the journal policy is written against.

        The conversion is where a wire shape that cannot be one of the five is refused: a
        ``rewritten`` with no state, an ``adapter_cut`` with no entries, an unknown ``NoMemory``
        reason. Refusing here (in phase one) rather than at the write keeps a malformed memory
        payload from aborting a transaction that has already written events.
        """
        if self.kind == "self_managed":
            return SelfManaged(session_id=self.session_id)
        if self.kind == "none":
            try:
                reason = NoMemoryReason(self.reason) if self.reason else NoMemoryReason.NOTHING_RAN
            except ValueError as exc:
                raise hs.CommitRefused(REFUSED_MALFORMED, field="memory.reason") from exc
            return NoMemory(reason=reason)
        if self.full is None:
            raise hs.CommitRefused(REFUSED_MALFORMED, field="memory.full")
        stamp = MemoryStamp(sdk=self.sdk or "", version=self.version)
        if self.kind == "rewritten":
            return Rewritten(full=self.full, stamp=stamp)
        if self.kind == "adapter_cut":
            if not self.entries:
                raise hs.CommitRefused(REFUSED_MALFORMED, field="memory.entries")
            return AdapterCut(full=self.full, entries=self.entries, stamp=stamp)
        return AppCut(full=self.full, stamp=stamp)


@dataclass(frozen=True)
class TurnCommit:
    """One prepared turn, as a runtime submits it — content only.

    Every identity the write needs (tenant, conversation, run, principal, generation) comes from
    the capability's :class:`~rb2.host.capability.SessionScope` and from the admitted run record,
    never from here. That is not a convention this class documents: a record that carries one of
    :data:`RESERVED_KEYS` is refused.
    """

    events: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    llm_calls: list[dict] = field(default_factory=list)
    memory: TurnMemory | None = None
    provider: str | None = None
    model: str | None = None
    channel: str | None = None
    title: str | None = None
    status: str = "completed"
    blob_refs: list[str] = field(default_factory=list)
    extension_state: dict = field(default_factory=dict)
    user_text: str | None = None
    sdk: str | None = None

    @classmethod
    def from_wire(cls, body: dict, *, max_events: int = MAX_TURN_EVENTS) -> TurnCommit:
        if not isinstance(body, dict):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="record")
        named = RESERVED_KEYS & set(body)
        if named:
            raise hs.CommitRefused(REFUSED_RESERVED_KEY, fields=sorted(named))
        events = _absent_or(body.get("events"), [])
        if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="events")
        if len(events) > max_events:
            raise hs.CommitRefused(REFUSED_TOO_MANY_EVENTS, events=len(events), limit=max_events)
        calls = _absent_or(body.get("llm_calls"), [])
        if not isinstance(calls, list) or any(not isinstance(call, dict) for call in calls):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="llm_calls")
        usage = _absent_or(body.get("usage"), {})
        extras = _absent_or(body.get("extension_state"), {})
        if not isinstance(usage, dict):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="usage")
        if not isinstance(extras, dict):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="extension_state")
        refs = _absent_or(body.get("blob_refs"), [])
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
            raise hs.CommitRefused(REFUSED_MALFORMED, field="blob_refs")
        status = body.get("status", "completed")
        if status not in COMMIT_STATUSES:
            raise hs.CommitRefused(REFUSED_MALFORMED, field="status")
        for name in ("provider", "model", "channel", "title", "user_text", "sdk"):
            value = body.get(name)
            if value is not None and not isinstance(value, str):
                raise hs.CommitRefused(REFUSED_MALFORMED, field=name)
        memory = body.get("memory")
        return cls(
            events=list(events),
            usage=dict(usage),
            llm_calls=list(calls),
            memory=None if memory is None else TurnMemory.from_wire(memory),
            provider=body.get("provider"),
            model=body.get("model"),
            channel=body.get("channel"),
            title=body.get("title"),
            status=status,
            blob_refs=list(refs),
            extension_state=dict(extras),
            user_text=body.get("user_text"),
            sdk=body.get("sdk"),
        )

    def as_wire(self) -> dict:
        return {
            "events": self.events,
            "usage": self.usage,
            "llm_calls": self.llm_calls,
            "memory": None if self.memory is None else self.memory.as_wire(),
            "provider": self.provider,
            "model": self.model,
            "channel": self.channel,
            "title": self.title,
            "status": self.status,
            "blob_refs": self.blob_refs,
            "extension_state": self.extension_state,
            "user_text": self.user_text,
            "sdk": self.sdk,
        }


@dataclass(frozen=True)
class PreparedTurn:
    """Phase one's output, and the only thing phase two will write.

    ``redacted`` and ``policy`` are provenance, not content: they are recorded in the commit's
    durable outcome so "was this turn redacted, and under which policy" is answerable afterwards
    from the record rather than from a log line that has since rotated away.
    """

    turn: TurnCommit
    outcome: MemoryOutcome
    redacted: bool
    policy: str | None


# --- the seams the pipeline itself has ---------------------------------------------------------


class TurnPolicy(Protocol):
    """The persistence policy (ADR 0083), as the host calls it for a runtime-prepared turn.

    Identical in shape to :class:`~rb2.core.persistence.PersistencePolicy`, and an
    ``async def prepare`` is accepted too — it is awaited on the worker thread that serves the
    commit, outside any transaction. A policy that raises refuses the turn, and no plaintext
    fallback is written.
    """

    def prepare(self, record: TurnRecord) -> TurnRecord: ...


class InCommitHooks(Protocol):
    """The ``in_commit`` half of :class:`~rb2.core.hooks.TurnHooks` — all this pipeline calls."""

    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None: ...


class PermissionResolver(Protocol):
    """The same resolver the :class:`~rb2.host.session.SessionAuthority` revalidates against.

    Passed the *open write transaction* here rather than a read snapshot: the point of asking a
    second time is that the answer may have changed since the capability was revalidated, and an
    answer read from an earlier snapshot would be exactly the stale one.
    """

    def __call__(self, view: ReadView, scope: SessionScope) -> Permission: ...


# --- the pipeline ------------------------------------------------------------------------------


class HostCommitPipeline:
    """The host's implementation of :class:`~rb2.host.session.CommitPipeline`.

    Constructed once per host beside the database and installed on the
    :class:`~rb2.host.session.SessionAuthority`. It holds the things a runtime must not: the
    :class:`~rb2.db.Database`, the memory cipher, the application's persistence policy, and the
    extensions whose ``in_commit`` hooks share the turn's atomicity.

    ``permissions`` should be the *same* resolver the authority revalidates with. Passing a
    different one would mean the turn was admitted under one rule and committed under another,
    which is the bug the second check exists to catch.
    """

    def __init__(
        self,
        db: Database,
        *,
        sdk: str = "agui",
        policy: TurnPolicy | None = None,
        memory_cipher: PayloadCipher | None = None,
        turn_hooks: Sequence[tuple[str, InCommitHooks]] = (),
        permissions: PermissionResolver | None = None,
        redact: bool = True,
        max_events: int = MAX_TURN_EVENTS,
    ) -> None:
        self.db = db
        self.sdk = sdk
        self.policy = policy
        self.memory_cipher = memory_cipher
        self.turn_hooks = tuple(turn_hooks)
        self.permissions = permissions
        self.redact = redact
        self.max_events = max_events

    # -- phase one: outside the transaction ------------------------------------------------------

    def prepare(self, scope: SessionScope, record: dict) -> PreparedTurn:
        """Parse, refuse, redact and apply the persistence policy — with nothing open.

        Called by the commit path *before* :func:`~rb2.history.host_schema.commit_once` opens its
        transaction. Everything here may be slow (a credential scan over a large turn, a policy
        that calls a key service); none of it may hold the writer. Every refusal raises
        :class:`~rb2.history.host_schema.CommitRefused`, which the caller records durably, so a
        retry of the same record gets the same answer without running the policy again.
        """
        turn = TurnCommit.from_wire(record, max_events=self.max_events)
        events = turn.events
        redacted = False
        if self.redact and events:
            # ADR 0057, and deliberately here: the scan must not hold the process-wide exclusive
            # writer, and the redacted events are what both the log and the outbox envelope carry.
            events = redacted_events(events, scope.conversation_id)
            redacted = True
        outcome = turn.memory.outcome() if turn.memory is not None else NoMemory(reason=NoMemoryReason.NOTHING_RAN)
        policy_name: str | None = None
        if self.policy is not None:
            policy_name = type(self.policy).__name__
            prepared = self._run_policy(
                TurnRecord(
                    events=[dict(event) for event in events],
                    memory=outcome,
                    usage=dict(turn.usage),
                    llm_calls=[dict(call) for call in turn.llm_calls],
                    title=turn.title,
                    user_text=turn.user_text,
                    extension_state=dict(turn.extension_state),
                )
            )
            events = list(prepared.events)
            outcome = prepared.memory if prepared.memory is not None else outcome
            turn = TurnCommit(
                events=events,
                usage=dict(prepared.usage),
                llm_calls=list(prepared.llm_calls),
                memory=turn.memory,
                provider=turn.provider,
                model=turn.model,
                channel=turn.channel,
                title=prepared.title,
                status=turn.status,
                blob_refs=turn.blob_refs,
                extension_state=dict(prepared.extension_state),
                user_text=prepared.user_text,
                sdk=turn.sdk,
            )
        else:
            turn = replace(turn, events=events)
        return PreparedTurn(turn=turn, outcome=outcome, redacted=redacted, policy=policy_name)

    def _run_policy(self, record: TurnRecord) -> TurnRecord:
        """The policy, sync or async, with its refusal turned into a durable one.

        The commit is served on a worker thread (the transport hands every operation to
        ``asyncio.to_thread``), so an ``async def prepare`` is run on a loop of its own here. A
        policy that raises — for any reason, including a key service being down — refuses the turn:
        ADR 0083's rule is that there is no plaintext fallback, and a refusal recorded as
        ``refused`` is the honest answer to "was my turn saved".
        """
        assert self.policy is not None
        try:
            prepared = self.policy.prepare(record)
            if inspect.isawaitable(prepared):
                if _loop_is_running():
                    raise PipelineMisuse(
                        "an async persistence policy cannot be awaited from a running event loop — "
                        "call prepare() from a worker thread"
                    )
                prepared = asyncio.run(_awaited(prepared))
        except PipelineMisuse:
            raise
        except PersistencePolicyError as exc:
            raise hs.CommitRefused(REFUSED_POLICY) from exc
        except Exception as exc:
            logger.exception("persistence policy failed; refusing the turn")
            raise hs.CommitRefused(REFUSED_POLICY) from exc
        if not isinstance(prepared, TurnRecord):
            raise hs.CommitRefused(REFUSED_POLICY)
        return prepared

    # -- phase two: inside commit_once's transaction ---------------------------------------------

    def __call__(self, txn: WriteView, scope: SessionScope, record: Any) -> dict:
        """Write the turn through the caller's open transaction. ADR 0127 §4 step 5.

        The :class:`~rb2.host.session.CommitPipeline` seam. Takes the :class:`PreparedTurn` from
        :meth:`prepare`; given a raw wire dict it will prepare it here, which is only safe when no
        persistence policy is installed (a policy may do external work, and the transaction is
        open) — with one installed that is :class:`PipelineMisuse`, recorded as ``failed``.

        Order is deliberate: the claim is re-checked first, then the permission, then the
        conversation's guards, and only then is anything written. Every refusal that reaches here
        aborts the transaction, so a turn is never half-written.
        """
        prepared = record if isinstance(record, PreparedTurn) else self._prepare_in_place(scope, record)
        turn = prepared.turn
        self._recheck_claim(txn, scope)
        self._recheck_permission(txn, scope)
        store = AguiStore(self.db, sdk=turn.sdk or self.sdk)
        try:
            with store.turn_in(
                txn, scope.tenant, scope.conversation_id, owner_user_id=self._owner(txn, scope), channel=turn.channel
            ):
                return self._write(store, txn, scope, prepared)
        except ConversationErasedError as exc:
            raise hs.CommitRefused(REFUSED_ERASED) from exc
        except ConversationOwnershipError as exc:
            raise hs.CommitRefused(REFUSED_OWNERSHIP) from exc

    def _prepare_in_place(self, scope: SessionScope, record: Any) -> PreparedTurn:
        if self.policy is not None:
            raise PipelineMisuse(
                "prepare() must be called outside the commit transaction when a persistence policy is installed"
            )
        return self.prepare(scope, record if isinstance(record, dict) else {})

    def _recheck_claim(self, txn: WriteView, scope: SessionScope) -> None:
        """The active claim, re-read inside the transaction that is about to write.

        :func:`~rb2.history.host_schema.begin_commit_in` already refused a run that is not live;
        this adds the fence the run record carries — a runtime replaced mid-turn holds a capability
        for an older generation, and its late commit must not land. Raising
        :class:`~rb2.history.host_schema.RunNotAdmitted` propagates out of ``commit_once``
        undecided, which is right: a run that may not write may not record an outcome either, and
        the runtime learns the truth from its next revalidation rather than from a commit row.
        """
        run = hs.run_is_live_in(txn, scope.run_id)
        if run.generation != scope.generation:
            raise hs.RunNotAdmitted(f"run {scope.run_id!r} was fenced to generation {run.generation}")
        if (
            run.tenant != scope.tenant
            or run.conversation_id != scope.conversation_id
            or run.principal != scope.principal
        ):
            raise hs.RunNotAdmitted(f"run {scope.run_id!r} no longer matches the capability presented")

    def _recheck_permission(self, txn: WriteView, scope: SessionScope) -> None:
        """Write access, re-decided inside the transaction.

        A share withdrawn while the agent was running is expected to take effect; without this the
        turn still lands and leaves a message in a transcript the writer can no longer see. A
        durable ``refused`` rather than a propagating error, because the answer is final: this turn
        will never be saved, and a retry must be told so without re-running the policy.
        """
        if self.permissions is None:
            return
        if not self.permissions(txn, scope).can_write:
            raise hs.CommitRefused(REFUSED_PERMISSION)

    def _owner(self, txn: WriteView, scope: SessionScope) -> str | None:
        """Whose conversation this turn was authorized against.

        On an existing row, the row's own owner — a write-shared conversation (ADR 0017) is
        legitimately continued by someone who does not own it, and passing the writer would make
        the store's ownership guard refuse the very turn the permission resolver just allowed. On a
        row that does not exist yet, the capability's principal, which is who the first turn of a
        new conversation creates it for.
        """
        row = txn.get(CONVERSATIONS, (scope.tenant, scope.conversation_id))
        if row is None:
            return scope.principal
        return row.get("user_id")

    def _write(self, store: AguiStore, txn: WriteView, scope: SessionScope, prepared: PreparedTurn) -> dict:
        """The turn itself: history, continuation, policy output — one transaction, in order."""
        turn = prepared.turn
        turn_index = store.next_turn_index(scope.tenant, scope.conversation_id)
        store.append_events(
            scope.tenant,
            scope.conversation_id,
            turn_index,
            scope.run_id,
            turn.events,
            pre_redacted=prepared.redacted,
        )
        store.append_usage(
            scope.tenant,
            scope.conversation_id,
            turn_index,
            turn.provider,
            turn.model,
            turn.usage,
            actor_user_id=scope.principal,
            channel=turn.channel,
        )
        if turn.blob_refs:
            # Only refs this conversation already holds a grant for: ``files.put`` linked them when
            # the runtime uploaded them, so this is the re-assertion, never a new grant.
            store.link_blobs(scope.tenant, scope.conversation_id, turn.blob_refs)
        if turn.llm_calls:
            store.append_llm_calls(scope.tenant, scope.conversation_id, turn_index, turn.llm_calls)
        memory_kind = journal_turn_memory(
            MemoryJournalStore(self.db, self.memory_cipher),
            scope.tenant,
            scope.conversation_id,
            prepared.outcome,
            base_seq=None if turn.memory is None else turn.memory.base_seq,
            prior=None if turn.memory is None else turn.memory.prior,
            txn=txn,
        )
        if isinstance(prepared.outcome, SelfManaged) and prepared.outcome.session_id:
            store.set_provider_session_id(scope.tenant, scope.conversation_id, prepared.outcome.session_id)
        if turn.title:
            store.set_title_if_empty(scope.tenant, scope.conversation_id, turn.title[:MAX_TITLE_LENGTH])
        # How the run ended, in the same transaction as the run itself: a separate write would cost
        # a second fsync on the exclusive writer, and a crash in the gap would leave a finished
        # conversation reading ``active`` forever.
        store.set_status(scope.tenant, scope.conversation_id, turn.status)
        ran = self._run_hooks(txn, scope, prepared, turn_index)
        return {
            "turn_index": turn_index,
            "events": len(turn.events),
            "memory": memory_kind,
            "status": turn.status,
            "sdk": store.sdk,
            "redacted": prepared.redacted,
            "policy": prepared.policy,
            "hooks": ran,
        }

    def _run_hooks(self, txn: WriteView, scope: SessionScope, prepared: PreparedTurn, turn_index: int) -> list[str]:
        """Extension ``in_commit`` hooks, server-side and in the turn's own transaction.

        Same atomicity as the turn (the annotations extension lands the labels with the turn they
        describe) and the same contract: the view is re-scoped per extension so each writes only
        its own tables, and a hook that raises aborts the whole commit — which is the only thing it
        may raise for. They stay *here*, on the host: an extension hook is server policy, and a
        second copy of it behind a capability would be a second policy.
        """
        if not self.turn_hooks:
            return []
        ctx = hook_context(scope, prepared)
        ran: list[str] = []
        for ext_id, hooks in self.turn_hooks:
            started = time.monotonic()
            hooks.in_commit(ctx, txn.scoped(ext_id), turn_index)
            held = time.monotonic() - started
            ran.append(ext_id)
            if held > IN_COMMIT_BUDGET_S:
                host_metrics().in_commit_over_budget.inc()  # T20
                logger.warning(
                    "extension %r held the commit transaction for %.2fs in in_commit "
                    "(conversation=%s, budget=%.2fs) — every other write in the process waited on it",
                    ext_id,
                    held,
                    scope.conversation_id,
                    IN_COMMIT_BUDGET_S,
                )
        return ran


def hook_context(scope: SessionScope, prepared: PreparedTurn) -> TurnContext:
    """The :class:`~rb2.core.adapter.TurnContext` an ``in_commit`` hook reads, built host-side.

    A hook written against the in-process runtime reads the turn's content and the conversation it
    belongs to off this object, so the host builds one from what it actually knows: the capability's
    scope for identity, the prepared record for content. Deliberately *not* a round trip through the
    runtime's context — the fields a hook must not be able to influence (tenant, conversation,
    principal, run) come from the scope, and anything the host does not have (the live run input,
    the session store, the blob store) is absent rather than reconstructed from the record.
    """
    turn = prepared.turn
    ctx = TurnContext(
        tenant_id=scope.tenant,
        conversation_id=scope.conversation_id,
        run_input=RunAgentInput(
            thread_id=scope.conversation_id,
            run_id=scope.run_id,
            state=None,
            messages=[],
            tools=[],
            context=[],
            forwarded_props=None,
        ),
        channel_id=turn.channel,
        user_text=turn.user_text,
    )
    ctx.memory_outcome = prepared.outcome
    ctx.usage = turn.usage
    ctx.llm_calls = turn.llm_calls
    ctx.provider = turn.provider
    ctx.model = turn.model
    ctx.blob_refs = list(turn.blob_refs)
    ctx.extras = turn.extension_state
    ctx.assistant_text = assistant_text_from_events(turn.events)
    ctx.tool_names = tool_names_from_events(turn.events)
    return ctx


def _loop_is_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


async def _awaited(value: Any) -> Any:
    return await value
