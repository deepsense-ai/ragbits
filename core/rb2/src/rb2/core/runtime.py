"""The runtime seam: one object a channel is handed, and the whole turn lifecycle behind it.

``AgentRuntime`` is the entire import surface a channel gets — ``run_turn``,
``read_conversation``, ``list_conversations``, ``rename_conversation``, ``erase_conversation``,
``read_blob``. It holds the database, the adapters, the extension hooks and the epilogue; it never
touches an ASGI app, a request, or ``app.state``, which is what lets a channel — or a test — hold
a runtime and nothing else.

AG-UI is the seam's language in both directions, in Python. ``run_turn`` takes a
``RunAgentInput`` and reads **only its trailing user message** — core rebuilds agent memory from
its own journal, so a channel supplies that one message and fabricates no history.
It returns a :class:`TurnHandle` that async-iterates **typed AG-UI event objects** (never encoded
frames — SSE is the web channel's business) and carries :meth:`TurnHandle.cancel`, the explicit
stop that makes "no feature ships work that can't be cancelled" true for a surface with no socket
to drop. ``ConversationBusy`` is raised at the seam rather than emitted in-stream.

The turn's own machinery lives here too: the producer task that runs the adapter and records the
turn, the one-turn-per-conversation gate, and ``_persist_turn`` — ONE write transaction per turn.
Per-turn persistence keeps the history layer's guarantees: everything commits under the
conversation row lock (``AguiStore.turn``), and a failed or cancelled run is still a recorded
turn (``status='error'``/``'cancelled'`` plus the RUN_ERROR event in the log). The event stream
is buffered in memory during the run and persisted at the end — a crash mid-run loses that run's
events but never corrupts prior turns.

Which agent serves a conversation: the conversation's registered ``sdk`` wins (agent memory is
not portable across SDKs); a new conversation takes ``forwardedProps.agent`` or the ``AGUI_AGENT``
env default. An ``sdk`` an extension reserves (``Extension.reserved_sdks``) is served by no agent:
its conversations are read-only.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any

from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageStartEvent,
)

from rb2.db import Context, Database, WriteView, apply_schemas
from rb2.history.blobs import RecordBlobStore
from rb2.history.memory_journal import MemoryFormatMismatch, MemoryJournalStore, PayloadCipher
from rb2.history.retention import ERASE_USAGE_MODES
from rb2.history.runners._common import error_summary
from rb2.history.stores.base import ConversationErasedError, ConversationOwnershipError, accepted_parent
from rb2.history.tables import BLOB_REFS, BLOBS, CORE, TURN_STATUS_UNHARVESTED, now_utc

from . import _conversations
from ._conversations import MAX_TITLE_LENGTH as MAX_TITLE_LENGTH
from ._conversations import InvalidConversationTitle as InvalidConversationTitle
from .access import AccessPolicy, OwnerOnlyAccess, resolve_access
from .adapter import (
    AgentAdapter,
    ContextWindowExceededError,
    MemoryOutcome,
    MemoryPolicy,
    NoMemory,
    NoMemoryReason,
    RunFailure,
    SelfManaged,
    TurnContext,
    attachment_kinds_of,
    memory_outcome_of,
    memory_policy_of,
)
from .after_reply import AfterReply, AfterReplyProducer
from .artifacts import (
    UploadLimits,
    attachment_parts,
    dehydrate_attachments,
    reject_attachment_kinds,
    reject_attachments,
    replayed_attachment_parts,
)
from .assignment import ASSIGNMENT_TIMEOUT, AgentAssignment, AgentRequest, resolve_agent_assignment
from .capability import Capability, merge_capabilities, reset_turn_capabilities, set_turn_capabilities
from .citations import TurnCitations, reset_turn_citations, set_turn_citations
from .config import default_agent
from .context import reset_turn_context, set_turn_context
from .epilogue import ANNOTATIONS_EXTRA_KEY, DEFAULT_EPILOGUE_BUDGET_S, Epilogue, EpilogueProducer
from .events import (
    RESUME_DECISIONS_EVENT,
    assistant_text_from_events,
    document_source_event,
    event_to_wire,
    is_resume,
    last_user_message,
    new_id,
    resume_decisions_event,
    tool_names_from_events,
    user_message_event,
)
from .extension import ConversationReads, Extension, ExtensionRoster, normalize_extensions, resolve_identity
from .feature_flags import FeatureFlags, FeatureFlagState, feature_payload, refuse_unflaggable
from .hooks import TurnHooks
from .identity import (
    IdentityContribution,
    IdentityOutcome,
    LinkedIdentities,
    LinkRefused,
    LocationCreated,
    LocationCreation,
    NoAuthProvider,
    ServiceAccount,
    ServiceAccountKey,
    ServiceAccountKeys,
    ServiceAccounts,
    UserDirectory,
    resolve_linked_identity,
)
from .persistence import (
    PersistencePolicy,
    PersistencePolicyError,
    TurnRecord,
    apply_record,
    journal_turn_memory,
)
from .principal import Principal, Speaker
from .registration import (
    SETTINGS_EXTRA_KEY,
    ChannelRoutedAdapter,
    user_context_from,
    validate_adapter_names,
    validate_reserved_names,
)
from .schemas import installed_schemas, run_schema_worker, schema_owners
from .scopes import (
    DirectScopes,
    ScopeAdministration,
    ScopeExplanation,
    ScopeProvenance,
    ScopeSource,
    apply_account_authority,
    resolve_scopes,
)
from .session_store import RedbSessionStore, delete_sessions
from .store import UNSAVED_TURN_KEY, AguiStore, Permission, owned_by, redacted_events
from .turn_events import TurnEvents, reset_turn_events, set_turn_events, wake_on_push
from .usage import bind_llm_call_sink, reset_llm_call_sink

logger = logging.getLogger("serve")


#: Resolves user ids to display names (``name or email``) — the directory lookup the runtime
#: needs to say "shared by Alice" and to stamp a write grantee's turn with its author. It is backed
#: by whichever extension contributes a :class:`~rb2.core.identity.UserDirectory`; core never
#: imports one, so the server hands the lookup in. Ids with no
#: resolvable name are simply absent from the result.
UserNames = Callable[[Sequence[str]], Awaitable[Mapping[str, str]]]

# The turn's agent run is produced off the consumer's call stack (see `AgentRuntime.run_turn`);
# these bridge the producer task to the handle.
_STREAM_DONE = object()  # queue sentinel: the producer has finished (or been torn down)
_STREAM_QUEUE_MAXSIZE = 256  # bounds in-memory buffering; a very slow consumer backpressures the run
# Strong refs to in-flight producer tasks. asyncio only weakly references scheduled tasks, and a
# producer must survive to finish its teardown + persist *after* the consumer has gone — otherwise
# it could be garbage-collected mid-cancellation. Process-wide on purpose: a SIGTERM tears down
# every turn in the process, whichever runtime started it.
_inflight_runs: dict[asyncio.Task, _Delivery] = {}
# Turns waiting on a predecessor's commit, keyed to the runtime admitting them: setting the
# event refuses the waiter. Process-wide for the same reason as `_inflight_runs` — SIGTERM stops
# every admission in the process, and only a waiter knows it is one.
_admission_stops: dict[asyncio.Event, AgentRuntime] = {}

#: How long one extension's ``in_commit`` hook may hold the turn transaction before it is named in
#: the log. Well under ``rb2.db.database.SLOW_WRITE_TXN_SECONDS``, on purpose: that watchdog fires
#: on the whole transaction and can only say *something* held the process's one writer, which with
#: several extensions installed is not an answer anyone can act on. This budget attributes the stall
#: to an extension id. Diagnostic only — the hook is never interrupted, because it is inside the
#: turn's transaction and killing it mid-write is not a repair.
IN_COMMIT_BUDGET_S = 0.25
#: How long a replay waits for a turn of the same conversation that is still being saved. The save
#: runs after the stream ends and includes the persistence policy (an application's redaction may allow 60 s),
#: so a reload right after a reply would otherwise read the conversation without that reply.
REPLAY_PERSIST_WAIT_S = 75.0
#: How long a turn waits for the previous turn of its conversation to finish committing — the
#: persistence policy, persist and after-commit hooks that follow a delivered reply —
#: before it is refused as ``ConversationBusy`` after all. As long as a replay waits for the same
#: save, for the same reason: an application's persistence policy may take that long.
ADMISSION_WAIT_S = REPLAY_PERSIST_WAIT_S
#: How long shutdown lets turns that are only committing finish before cancelling them,
#: at most — the server clips it to what is left of ``RAGBITS_SHUTDOWN_BUDGET_S``.
DRAIN_COMMIT_WAIT_S = 25.0

#: What a writer is told when the turn ran but could not be recorded. A fixed literal:
#: the exceptions behind it quote the conversation id, and a persist-path failure must never reach
#: the client as ``str(exc)``. Deliberately silent about *why* — an erase and a revoked grant are
#: the owner's business, not the grantee's — which is why the log keeps `cause=` and the wire
#: does not.
TURN_NOT_SAVED_MESSAGE = "This turn wasn't saved — the conversation changed while the agent was replying."
#: The CUSTOM event a turn opens with when its writer's previous turn could not be recorded after
#: they had moved on: ``{"message": PREVIOUS_TURN_NOT_SAVED_MESSAGE}``. Informational —
#: this turn runs. The failure is remembered in ``conversations.metadata`` (``UNSAVED_TURN_KEY``),
#: content-free, so it survives a restart between the two turns.
TURN_NOT_SAVED_EVENT = "ragbits.turn_not_saved"
#: The forwarded property a client names a new conversation's parent in. Read only on the
#: turn that creates the conversation; ignored on every later one.
PARENT_CONVERSATION_PROP = "parent_conversation_id"
PREVIOUS_TURN_NOT_SAVED_MESSAGE = "Your previous reply wasn't saved, so it won't be in this conversation's history."


def cancel_inflight_runs() -> int:
    """Tear down every turn in flight — each producer records its interrupted turn as ``cancelled``
    on the way out (see ``AgentRuntime._produce_turn``). A turn whose reply was already delivered is
    in its commit: it is detached instead, and the runtime's drain joins it. Returns how
    many turns were cancelled or detached."""
    runs = [(task, delivery) for task, delivery in _inflight_runs.items() if not task.done()]
    for task, delivery in runs:
        if delivery.reply_delivered:
            delivery.detach(task)
        else:
            task.cancel()
    # A turn waiting on a commit has no task yet; refuse it, or it would start after the cancel.
    for stop in _admission_stops:
        stop.set()
    return len(runs)


class RuntimeClosing(RuntimeError):
    """The runtime is shutting down and admits no new turn — including one that was waiting on its
    conversation's previous commit when shutdown began. A channel renders it as a
    retry-later refusal; it is not a failure of the turn."""

    def __init__(self) -> None:
        super().__init__("AgentRuntime is closing")


class ConversationBusy(Exception):
    """Someone else is replying in this conversation right now.

    Raised by :meth:`AgentRuntime.run_turn` *before* any turn starts — the one-turn-at-a-time gate
    refused the claim. A channel renders it its own way; the web channel keeps emitting
    ``RUN_ERROR code=conversation_busy`` on the wire so the frontend is unchanged.
    """

    def __init__(self, conversation_id: str) -> None:
        super().__init__("someone else is replying in this conversation — try again in a moment")
        self.conversation_id = conversation_id


class _Delivery:
    """Shared handle↔producer state: the events the consumer has actually taken, and whether the
    run's reply has been delivered whole.

    The producer reads ``count`` when persisting a *cancelled* turn so the event log records only
    what the user saw — never events still backlogged in the bounded queue when the consumer went
    away. ``finished_at`` is the streamed position of the run's ``RUN_FINISHED``: once the consumer
    has taken it the reply is complete and the rest of the turn is its commit, which a
    departing consumer no longer cancels — it *detaches*, stopping only the after-reply work.
    """

    __slots__ = ("after_reply", "committing", "count", "detached", "finished_at", "queue", "superseded")

    def __init__(self, queue: asyncio.Queue | None = None) -> None:
        self.count = 0
        self.finished_at: int | None = None
        self.detached = False
        self.committing = False  # the run, adapter teardown included, is over: only the commit is left
        self.superseded = False  # the conversation's next turn arrived: after-reply work is moot
        self.after_reply: asyncio.Task | None = None
        self.queue = queue

    @property
    def reply_delivered(self) -> bool:
        """Whether the consumer has taken the run's ``RUN_FINISHED`` — the whole reply."""
        return self.finished_at is not None and self.count >= self.finished_at

    def stop_after_reply(self) -> None:
        """Cancel the turn's after-reply producers, if any are still running."""
        if self.after_reply is not None and not self.after_reply.done():
            self.after_reply.cancel()

    def detach(self, task: asyncio.Task | None = None) -> None:
        """The consumer left after the reply: stop the after-reply work and drop whatever the
        stream still holds, so a producer blocked on the bounded queue is never stranded. An
        adapter still tearing down is interrupted (``task``, one-shot): the turn is recorded as
        active either way, and only the commit is past interrupting."""
        if task is not None and not self.committing and not task.done():
            task.cancel()
        self.detached = True
        self.stop_after_reply()
        if self.queue is not None:
            while not self.queue.empty():
                self.queue.get_nowait()


class TurnHandle:
    """One running turn: async-iterate it for typed AG-UI events; ``cancel()`` to stop it.

    The events are the adapter's, in order, followed by whatever the post-commit hooks and
    epilogue emit; iteration ends when the turn has been recorded. A pre-stream refusal (an
    unknown agent, an oversized upload, a conversation the caller may not write to) is delivered
    as a single ``RUN_ERROR`` event, the same way the adapter's own failures are — so a channel
    has one rendering path for "this turn did not happen".

    An event counts as **delivered** the moment the consumer comes back for the next one: that is
    the signal the previous one reached its destination. A cancelled turn persists exactly the
    delivered prefix.

    ``cancel()`` is a plain one-shot task cancellation. The producer catches it, tears the adapter
    down (the SDK's own cleanup runs — a CLI subprocess killed, an HTTP stream aborted), records the
    interrupted turn as ``status='cancelled'`` and releases the conversation. It returns at once;
    the bookkeeping completes on the producer's own stack, which is what keeps it from being
    re-cancelled by whatever made the consumer leave. A no-op once the turn is done. Once the
    consumer has taken ``RUN_FINISHED`` there is no run left to stop: ``cancel()`` then detaches the
    consumer — the after-reply producers stop, the commit finishes unwatched.
    """

    def __init__(self, conversation_id: str, queue: asyncio.Queue, delivery: _Delivery) -> None:
        self.conversation_id = conversation_id
        self._queue = queue
        self._delivery = delivery
        self._task: asyncio.Task | None = None
        self._pending = False  # an event was handed out and not yet acknowledged by a further pull
        self._exhausted = False

    @classmethod
    def _refused(cls, conversation_id: str, event: RunErrorEvent) -> TurnHandle:
        """A handle that yields one terminal event and nothing else — no task, nothing to cancel."""
        queue: asyncio.Queue = asyncio.Queue()
        queue.put_nowait(event)
        queue.put_nowait(_STREAM_DONE)
        return cls(conversation_id, queue, _Delivery())

    def __aiter__(self) -> TurnHandle:
        return self

    async def __anext__(self) -> BaseEvent:
        if self._pending:
            # Count the previous event only now: a consumer that vanished mid-handoff never asks
            # again, so an event it never received is never counted.
            self._delivery.count += 1
            self._pending = False
        if self._exhausted:
            raise StopAsyncIteration
        if self._task is not None and self._task.done() and self._queue.empty():
            self._exhausted = True
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is _STREAM_DONE:
            self._exhausted = True
            raise StopAsyncIteration
        self._pending = True
        return item

    def cancel(self) -> None:
        if self._task is None or self._task.done():
            return
        if self._delivery.reply_delivered:
            # The whole reply reached the consumer: what is left is the turn's commit, which must
            # finish whether anyone listens or not. Only the after-reply work stops.
            self._delivery.detach(self._task)
            return
        self._task.cancel()

    @property
    def done(self) -> bool:
        """Whether the producer has finished — the turn is recorded, nothing left to cancel."""
        return self._task is None or self._task.done()


class _ActiveTurns:
    """Local runtime gate, complemented by Database conversation claims across workers.

    ``try_acquire`` and ``release`` run synchronously on the event loop. The database
    claim remains held until the producer task finishes, even after this local gate releases.
    """

    def __init__(self) -> None:
        self._active: set[tuple[str, str]] = set()

    def try_acquire(self, tenant_id: str, conversation_id: str) -> bool:
        key = (tenant_id, conversation_id)
        if key in self._active:
            return False
        self._active.add(key)
        return True

    def release(self, tenant_id: str, conversation_id: str) -> None:
        self._active.discard((tenant_id, conversation_id))


class AdapterReportedError(Exception):
    """A failure the adapter reported by *yielding* a terminal RUN_ERROR rather than raising.

    Carries no new information to the client — its message is the one already on the wire. It
    exists so the turn is classified as failed (status, ``on_turn_error`` hooks, no epilogue) on
    the paths that report errors as events: the Pydantic SDK swallows run exceptions into a
    RUN_ERROR, and the ragbits ChatInterface path maps v1's ``ErrorResponse`` onto one
    (an adapter-emitted RUN_ERROR marks the turn errored).
    """


def _settle(saving: asyncio.Future | None) -> None:
    """Release whoever waits on a turn's save — idempotent, so every exit path may call it."""
    if saving is not None and not saving.done():
        saving.set_result(None)


def _run_error_event(exc: Exception) -> RunErrorEvent:
    """Classify an agent-run failure into a RUN_ERROR the frontend can act on.

    Duck-typed on purpose — core must not import any provider SDK — so a provider's typed
    rate-limit/timeout exception is recognised by its HTTP status or class name, whichever SDK
    raised it (OpenAI ``RateLimitError``/``APITimeoutError``, an Anthropic/Claude status error,
    etc.). Rate-limit/timeout carry a short user-facing "retry" message rather than the raw provider
    string. A ``RunFailure`` keeps the application's own code and message. Anything
    unrecognised keeps ``agent_error`` + the scrubbed ``error_summary``.

    Adapters that report a failure by *yielding* a terminal RUN_ERROR (the Pydantic path, and the
    ragbits ChatInterface path for a v1 ``ErrorResponse``) never reach this function — their event
    is already on the wire. The stream loop classifies those into an ``AdapterReportedError`` so
    the *turn* is still recorded as failed; it does not re-emit or re-word them."""
    if isinstance(exc, ContextWindowExceededError):
        # The adapter already wrote the message for the end user (and may have left compacted memory
        # in the turn's MemoryOutcome — persisted below even on error).
        return RunErrorEvent(message=str(exc), code="context_limit")
    if isinstance(exc, RunFailure):
        return RunErrorEvent(message=str(exc), code=exc.code)
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    name = type(exc).__name__.lower()
    if status == 429 or "ratelimit" in name:  # noqa: PLR2004 - 429 Too Many Requests
        return RunErrorEvent(message="The model is rate-limited right now — please retry shortly.", code="rate_limited")
    if "timeout" in name or status in (408, 504):
        return RunErrorEvent(message="The model request timed out — please try again.", code="timeout")
    return RunErrorEvent(message=error_summary(exc), code="agent_error")


def _is_unharvested(outcome: MemoryOutcome) -> bool:
    """Whether this turn's outcome is the lost one — the agent function never yielded its handle.

    A predicate rather than an equality check against a constructed ``NoMemory``: the reason is the
    only field that decides this, and value equality would start answering ``False`` the day
    ``NoMemory`` grows a second one.
    """
    return isinstance(outcome, NoMemory) and outcome.reason is NoMemoryReason.NOT_HARVESTED


async def _no_user_names(_ids: Sequence[str]) -> Mapping[str, str]:
    return {}


class AgentSpace:
    """One agent's agent-space resolution: its ``(extension id, hooks)`` pairs and
    ``(extension id, provider)`` pairs, in the agent's declared extension order. The id scopes
    each in-commit write view to the extension's own table namespace."""

    __slots__ = ("capability_providers", "turn_hooks")

    def __init__(self, extensions: Sequence[Extension], unavailable: frozenset[str] = frozenset()) -> None:
        self.turn_hooks: list[tuple[str, TurnHooks]] = [
            (e.id, e.hooks)
            for e in extensions
            if e.hooks is not None and (e.id not in unavailable or e.turn.hooks_when_unavailable)
        ]
        self.capability_providers: list[tuple[str, Any]] = [
            (e.id, e.capability) for e in extensions if e.capability is not None and e.id not in unavailable
        ]

    def without(self, extension_ids: frozenset[str]) -> AgentSpace:
        """This agent space minus ``extension_ids`` — the extensions switched off by a feature flag.
        Order is kept; with nothing to drop it is this space itself."""
        if not extension_ids:
            return self
        narrowed = AgentSpace(())
        narrowed.turn_hooks = [(ext_id, hooks) for ext_id, hooks in self.turn_hooks if ext_id not in extension_ids]
        narrowed.capability_providers = [
            (ext_id, provider) for ext_id, provider in self.capability_providers if ext_id not in extension_ids
        ]
        return narrowed


async def start_channel(start: Callable[[AgentRuntime], Awaitable[None]], runtime: AgentRuntime) -> None:
    # Channel.start promises an Awaitable, which may be a Future rather than a coroutine.
    await start(runtime)


class AgentRuntime:
    """The agent behind one server, as a channel sees it.

        Constructed once at app build with everything a turn needs, so a channel can mount against
        it before any request; the database it runs over is attached in the app lifespan through
        :meth:`open` (a server must not create a database file just by being imported). Every
        argument is a plain value or callable, so a test can build one with a database and a stub
        adapter and nothing else — passing ``db`` to the constructor opens it on the spot.

        ``extensions`` is the resolved extension set the runtime runs with (id-sorted); it is what
        :meth:`feature_config` snapshots and what a channel reads its surfaces off.
        ``erase_usage`` is validated at construction and applies to every conversation erasure:
        ``"tombstone"`` (default) keeps anonymous billing; ``"delete"`` removes the billing rows.

    The dev escape hatch is not a runtime flag: it rides the principal
        (``principal.anonymous``), so an ownerless row is claimable, and sharing off,
        only for the caller the hatch actually produced — a real user signed in on the same server does
        not inherit either. ``user_names`` is the directory lookup described at :data:`UserNames`.
    ``rosters`` is ``{agent name: ExtensionRoster}`` — each agent's declared
        agent space, resolved here, at build, so a pin naming an id that is not
        installed fails the boot; an agent with no roster gets every installed extension in id order.
    ``feature_flags`` is ``{extension id: default}`` for the extensions the application put behind
        a feature flag; one switched off runs no hooks, merges no capability and
        publishes ``{"enabled": false}``, and :meth:`feature_enabled` is the answer an extension
        may consult itself.
    """

    def __init__(
        self,
        db: Database | None = None,
        adapters: dict[str, AgentAdapter] | None = None,
        *,
        extensions: Mapping[str, Extension] | None = None,
        rosters: Mapping[str, ExtensionRoster] | None = None,
        epilogue: Sequence[EpilogueProducer] = (),
        epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S,
        after_reply: Sequence[AfterReplyProducer] = (),
        memory_cipher: PayloadCipher | None = None,
        persistence_policy: PersistencePolicy | None = None,
        defer_title: bool | None = None,
        user_names: UserNames | None = None,
        access: AccessPolicy | None = None,
        linked_identities: Sequence[LinkedIdentities] | None = None,
        erase_usage: str = "tombstone",
        uploads_enabled: bool = False,
        upload_limits: UploadLimits | None = None,
        identity: IdentityContribution | None = None,
        feature_flags: Mapping[str, bool] | None = None,
    ) -> None:
        if erase_usage not in ERASE_USAGE_MODES:
            raise ValueError(f"erase_usage must be one of {ERASE_USAGE_MODES}, got {erase_usage!r}")
        self._erase_usage = erase_usage
        self._db: Database | None = None
        self._claimed = False
        self._pending_adapters = adapters
        self._adapters: dict[str, AgentAdapter] | None = None
        # A configured catalog (an ExtensionSource) is produced into its extension here.
        self.extensions: dict[str, Extension] = normalize_extensions(extensions or {})
        # The extensions the application put behind a feature flag, checked here so a
        # flag on an extension that is not served, or on one that cannot be switched, fails the boot.
        for ext_id in feature_flags or {}:
            if ext_id not in self.extensions:
                raise ValueError(
                    f"extension {ext_id!r} is behind a feature flag but is not enabled on this server "
                    "— install it, or drop the disable() / RAGBITS_DISABLE_EXTENSIONS entry."
                )
            refuse_unflaggable(self.extensions[ext_id])
        self.feature_flags = FeatureFlags(feature_flags)
        # What each extension's lifespan yielded, filled while the server runs: how a
        # channel or another extension reaches a feature's service without importing it.
        self.extension_states: dict[str, Any] = {}
        # The sdks no agent may serve (`Extension.reserved_sdks`): a conversation pinned to
        # one is read-only for everyone, and no adapter may ever be registered under one.
        self._reserved_sdks: frozenset[str] = frozenset(
            sdk for ext in self.extensions.values() for sdk in ext.reserved_sdks
        )
        # Snapshotted at construction, not per call: the payload is public and an extension
        # config() that raises must fail the boot that can fix it, not every client's boot
        # config forever after (one payload, whichever channel serves it).
        self._feature_config = {ext.id: feature_payload(ext) for ext in self.extensions.values()}
        self._unavailable = frozenset(k for k, v in self._feature_config.items() if v.get("enabled") is False)
        # Agent space, per agent: every installed extension in id order is what an
        # undeclared agent — and the read paths, which have no agent — get; a declared roster is
        # resolved once here, where a bad pin is a boot error rather than a turn-time surprise.
        self._every_extension = AgentSpace(list(self.extensions.values()), self._unavailable)
        self._agent_spaces: dict[str, AgentSpace] = {
            name: AgentSpace(roster.order(self.extensions, agent=name), self._unavailable)
            for name, roster in (rosters or {}).items()
        }
        self.epilogue = list(epilogue)
        self.epilogue_budget_s = epilogue_budget_s
        self.after_reply = list(after_reply)
        self.memory_cipher = memory_cipher
        self.persistence_policy = persistence_policy
        # Whether the first-turn title waits for the final turn transaction instead of landing
        # with the registry row at first contact. Omitted (`None`), it follows the policy: with a
        # policy the title is deferred, so the policy's prepared title is the one stored and the
        # raw first message never reaches the registry row; without one it lands early. An
        # explicit value wins either way — `False` with a policy that only redacts events keeps
        # the early title and the sidebar entry it gives a run killed mid-stream.
        self.defer_title = persistence_policy is not None if defer_title is None else defer_title
        # The attachment caps the request gate enforces — the application's when it set them
        # (`RagbitsApp.set_uploads`: application-wide, whichever channel admitted the turn),
        # core's otherwise; the same values the web channel publishes as `ui.upload_limits`, so the
        # composer refuses what this gate would refuse.
        self.uploads_enabled = uploads_enabled
        self.upload_limits: UploadLimits = upload_limits or UploadLimits()
        self._default_user_names: UserNames = user_names or _no_user_names
        self._user_names = self._default_user_names
        # The request-free half of the identity seam, in precedence order — the
        # contributor's resolver first, the no-auth hatch (when installed) last. Built per lifespan
        # from `identity`, like the directory, unless a caller passes the chain outright (tests).
        self._linked_override = list(linked_identities) if linked_identities is not None else None
        self._linked: list[LinkedIdentities] | None = None
        # Resolve every single-contributor policy before admitting requests.
        self._scope_source: ScopeSource | None = resolve_scopes(self.extensions)
        self._assignment: tuple[str, AgentAssignment] | None = resolve_agent_assignment(self.extensions)
        # The one access decision, resolved once at construction: which
        # extension answers "may this caller reach a conversation they do not own". Resolved from
        # the extension set unless a caller passes one outright (tests, an embedding host); with
        # no contributor installed this is `OwnerOnlyAccess` and a conversation reaches its owner
        # alone. Held as one object because `run_turn` authorizes and `_persist_turn` re-checks
        # against it minutes later — those two must never consult different policies.
        self.access: AccessPolicy = access or resolve_access(self.extensions)
        self.active_turns = _ActiveTurns()
        self._owned_runs: set[asyncio.Task] = set()
        # Keyed like `_ActiveTurns` and the store: a conversation id is unique only within a tenant.
        self._persisting: dict[tuple[str, str], set[asyncio.Future]] = {}
        # Each conversation's latest turn, and the conversations a turn is waiting on.
        self._turns: dict[tuple[str, str], tuple[asyncio.Task, _Delivery]] = {}
        self._waiting: set[tuple[str, str]] = set()
        # Model calls recorded after commit, being written off the loop; drain joins them.
        self._late_bills: set[asyncio.Task] = set()
        self._closing = False
        self._identity = identity if identity is not None else resolve_identity(self.extensions)
        self._directory: UserDirectory | None = None
        if db is not None:
            self.open(db)

    # --- lifecycle -------------------------------------------------------------------------------

    def open(
        self, db: Database, adapters: dict[str, AgentAdapter] | None = None, *, user_names: UserNames | None = None
    ) -> None:
        """Attach the database (and the adapters) the runtime runs over — the app lifespan's
        call, once the server owns its database. The first open uses the constructor's
        adapters unless explicitly overridden. Closing detaches them until supplied again.
        ``user_names`` replaces the directory lookup when it, too, needs the database. An agent
        registered under an extension's reserved sdk raises ``ValueError``."""
        with self._claim_lifespan():
            self._attach(db, adapters, user_names=user_names)

    @contextlib.contextmanager
    def _claim_lifespan(self) -> Iterator[None]:
        """Reserve this runtime before either host acquires a database or yields to a worker."""
        if self._claimed or self.is_open:
            raise RuntimeError("AgentRuntime is already open or starting")
        self._claimed = True
        try:
            yield
        finally:
            self._claimed = False

    def _attach(
        self, db: Database, adapters: dict[str, AgentAdapter] | None, *, user_names: UserNames | None = None
    ) -> None:
        effective = self._validated_adapters(adapters)
        self._closing = False
        self._db = db
        self._adapters = effective
        self._pending_adapters = None
        if user_names is not None:
            self._user_names = user_names

    def _validated_adapters(self, adapters: dict[str, AgentAdapter] | None) -> dict[str, AgentAdapter]:
        effective = (self._pending_adapters or {}) if adapters is None else adapters
        self._refuse_reserved(effective)
        validate_adapter_names(effective)
        return effective

    def _refuse_reserved(self, adapters: Mapping[str, AgentAdapter]) -> None:
        validate_reserved_names(adapters.keys() | {a.sdk for a in adapters.values()}, self._reserved_sdks)

    def close(self) -> None:
        """Detach lifespan resources after the caller has stopped all runtime work.

        The database belongs to the caller and remains open. Repeated close is harmless;
        a later :meth:`open` may attach a new database and adapter registry.
        """
        self._db = None
        self.feature_flags.invalidate()
        self._user_names = self._default_user_names
        self._pending_adapters = None
        self._adapters = None
        self._directory = None
        self._linked = None

    @property
    def identity(self) -> IdentityContribution | None:
        """The configured principal-resolution seam; HTTP request context stays with its caller."""
        self.db
        return self._identity

    @property
    def directory(self) -> UserDirectory | None:
        """The current lifespan's user directory, constructed only when requested."""
        database = self.db
        if self._directory is None and self._identity is not None and self._identity.directory is not None:
            self._directory = self._identity.directory(database)
        return self._directory

    @property
    def linked_identities(self) -> list[LinkedIdentities]:
        """The current lifespan's request-free identity chain, in precedence order: the
        identity contributor's resolver, then the no-auth hatch when it is one of the providers —
        the same hatch object the HTTP chain ends in, so a channel with no request resolves a
        principal by exactly the rules a browser is held to."""
        database = self.db
        if self._linked_override is not None:
            return self._linked_override
        if self._linked is None:
            chain: list[LinkedIdentities] = []
            if self._identity is not None:
                if self._identity.linked_identities is not None:
                    chain.append(self._identity.linked_identities(database))
                chain.extend(p for p in self._identity.providers if isinstance(p, NoAuthProvider))
            self._linked = chain
        return self._linked

    @contextlib.asynccontextmanager
    async def lifespan(
        self, db_factory: Callable[[], Database], adapters: dict[str, AgentAdapter] | None = None
    ) -> AsyncIterator[AgentRuntime]:
        """Own a headless database, schemas, channels and turns without constructing an HTTP host.

        The supplied factory opens at entry. HTTP extension lifespans, mounts and serving/replication
        policy belong to the HTTP host and are not started by this core resource context.
        """
        async with contextlib.AsyncExitStack() as resources:
            resources.enter_context(self._claim_lifespan())
            # A declaration error must not create a database or apply schema upgrades.
            self._validated_adapters(adapters)
            database = db_factory()
            resources.callback(database.close)
            await run_schema_worker(
                apply_schemas, database, installed_schemas(self.extensions), schema_owners(self.extensions)
            )
            self._attach(database, adapters)
            resources.callback(self.close)
            resources.push_async_callback(self.drain)
            channels: list[asyncio.Task] = []
            try:
                for extension in self.extensions.values():
                    if extension.channel is not None and extension.channel.start is not None:
                        channels.append(
                            asyncio.create_task(
                                start_channel(extension.channel.start, self), name=f"channel:{extension.id}"
                            )
                        )
                # Surface immediate startup failures before handing resources to a worker.
                await asyncio.sleep(0)
                for task in channels:
                    if task.done():
                        task.result()
                yield self
            finally:
                for task in channels:
                    task.cancel()
                if channels:
                    await asyncio.gather(*channels, return_exceptions=True)

    async def drain(self, commit_wait_s: float = DRAIN_COMMIT_WAIT_S) -> None:
        """Refuse new turns, then cancel and join only this runtime's producers before closing.

        A turn whose reply was already delivered is only committing: it is detached and given up
        to ``commit_wait_s`` to finish, so a deploy does not drop a reply the writer has read;
        the server passes what is left of its shutdown budget. Whatever is still
        running after that is cancelled like the rest."""
        self._closing = True
        for stop, runtime in _admission_stops.items():
            if runtime is self:
                stop.set()
        committing = []
        for task, delivery in self._turns.values():
            if delivery.reply_delivered:
                delivery.detach(task)
                committing.append(task)
        if committing:
            await asyncio.wait(committing, timeout=commit_wait_s)
        tasks = tuple(self._owned_runs)
        for task in tasks:
            task.cancel()
        if tasks:
            joined = asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                while not joined.done():
                    try:
                        await asyncio.shield(joined)
                    except asyncio.CancelledError:
                        continue
                joined.result()
                raise
        # Late model-call writes are short and already in a worker thread: joined, never
        # cancelled, so the caller does not close the database under them.
        if self._late_bills:
            await asyncio.gather(*tuple(self._late_bills), return_exceptions=True)

    @property
    def db(self) -> Database:
        if self._db is None:
            raise RuntimeError("AgentRuntime is not open — the app lifespan opens it with its database")
        return self._db

    @property
    def adapters(self) -> dict[str, AgentAdapter]:
        if self._adapters is None:
            raise RuntimeError("AgentRuntime is not open — the app lifespan opens it with its adapters")
        return self._adapters

    @property
    def is_open(self) -> bool:
        return self._db is not None

    def feature_config(self) -> dict[str, dict]:
        """``features[id]`` for every enabled extension — one payload, snapshotted at build.
        A feature with an explicit false ``enabled`` is unavailable. A channel serves
        it (the web channel under ``/api/config``) or reads it in-process. A fresh copy each
        call, so a caller editing it cannot poison the snapshot. What a channel publishes is
        :meth:`current_feature_config`, which applies the feature flags on top."""
        return copy.deepcopy(self._feature_config)

    async def current_feature_config(self) -> dict[str, dict]:
        """:meth:`feature_config` with every extension a feature flag switched off published as
        ``{"enabled": False}`` and nothing else (the availability rule): the
        payload is public, so it says on or off and never who switched it or when."""
        features = self.feature_config()
        for ext_id in await self._flagged_off():
            features[ext_id] = {"enabled": False}
        return features

    # --- feature flags ----------------------------------------------------------------

    async def feature_enabled(self, extension_id: str) -> bool:
        """True for a loaded, active feature whose runtime flag permits it."""
        if extension_id not in self._feature_config or extension_id in self._unavailable:
            return False
        return await self.feature_flags.is_enabled(self._db, extension_id)

    async def switched_off(self) -> frozenset[str]:
        """Features unavailable through their static payload or a live operator switch."""
        return self._unavailable | await self._flagged_off()

    async def _flagged_off(self) -> frozenset[str]:
        enabled = await self.feature_flags.enabled(self._db)
        return frozenset(ext_id for ext_id, on in enabled.items() if not on)

    async def feature_flag_states(self) -> list[FeatureFlagState]:
        """Every flagged extension with its default and its current answer — the console's list."""
        return await self.feature_flags.states(self.db)

    async def set_feature_enabled(self, extension_id: str, enabled: bool, *, by: str | None) -> FeatureFlagState:
        """Switch one flagged extension on or off; this process applies it at once, others sharing
        the database within the snapshot's TTL. Raises ``UnknownFeatureFlag`` for an id the
        application did not put behind a flag."""
        return await self.feature_flags.set(self.db, extension_id, enabled, by=by)

    def extension_state(self, extension_id: str) -> Any:
        """What ``extension_id``'s lifespan yielded — ``None`` while the server is not
        running or that extension yields no state."""
        return self.extension_states.get(extension_id)

    @property
    def turn_hooks(self) -> list[tuple[str, TurnHooks]]:
        """Every installed extension's hooks, in id order — the read paths' set (a conversation
        read has no agent). A turn's set is :meth:`agent_space`'s."""
        return self._every_extension.turn_hooks

    async def _read_hooks(self) -> list[tuple[str, ConversationReads]]:
        """The read paths' hooks — every installed extension's ``Server.conversation_reads``, in id
        order — without the extensions a feature flag switched off."""
        off = await self.switched_off()
        return [
            (ext_id, reads)
            for ext_id, ext in sorted(self.extensions.items())
            if ext_id not in off and (reads := ext.conversation_reads) is not None
        ]

    def agent_space(self, agent_name: str | None) -> AgentSpace:
        """The hooks and capability providers ``agent_name``'s turns run, in its declared order;
        every installed extension, alphabetically, for an agent that declared no roster."""
        return self._agent_spaces.get(agent_name, self._every_extension) if agent_name else self._every_extension

    # --- who a message is for, when there is no request --------------------------------

    @property
    def scope_source(self) -> ScopeSource | None:
        """The policy shared by this runtime and its HTTP routes."""
        return self._scope_source

    async def held_scopes(self, principal: Principal) -> frozenset[str] | None:
        """What ``principal`` holds, asked of the extension that decides scopes
        — the request-free twin of :func:`rb2.core.scopes.held_scopes`, for a channel that holds
        the runtime and no app. ``None`` when no installed extension decides scopes, or when the one
        that does fails to answer; every gate reads that as holding nothing (fail closed)."""
        if self._scope_source is None:
            return None
        try:
            return await self._scope_source.scopes_for(principal, self.db)
        except Exception:
            logger.exception("the scope source could not answer — this caller is treated as holding none")
            return None

    async def principal_for_identity(self, provider: str, subject: str) -> IdentityOutcome:
        """Who a linked identity is — how a channel with no HTTP request from the person (a Slack
        message, a webhook) learns which principal a message is for.

        The channel presents the transport's authenticated ``(provider, subject)`` and vouches for
        nothing; the identity contributor answers, with the same three outcomes as the HTTP
        chain: ``Absent`` (nobody linked this subject — offer to connect), ``Rejected`` (linked, but
        this project no longer admits the account — say so and stop), ``Resolved`` (the principal to
        hand :meth:`run_turn`, tenant and roles included).
        """
        outcome = await resolve_linked_identity(self.linked_identities, provider, subject)
        # The same last word as `get_principal`: a message is held to the record too.
        return await apply_account_authority(self._scope_source, outcome, self.db)

    async def link_identity(
        self,
        *,
        user_id: str,
        tenant_key: str,
        provider: str,
        subject: str,
        email: str | None,
        email_verified: bool,
    ) -> None:
        """Record ``(provider, subject)`` as one more way to prove ``user_id`` — for a caller the
        channel has *already* authenticated by other means (a signed-in browser finishing a connection's
        consent round trip). The contributor decides what it records; a refusal is
        :class:`~rb2.core.identity.LinkRefused` with a reason written for the user."""
        await self._linker().link(
            user_id=user_id,
            tenant_key=tenant_key,
            provider=provider,
            subject=subject,
            email=email,
            email_verified=email_verified,
        )

    async def unlink_identity(self, *, user_id: str, provider: str) -> int:
        """Forget every ``provider`` subject that proves ``user_id``; returns how many were forgotten."""
        return await self._linker().unlink(user_id=user_id, provider=provider)

    # --- service accounts and the locations assigned to them ---------------------------

    async def provision_location(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: Sequence[str],
        origin_source: str | None = None,
    ) -> ServiceAccount:
        """Assign a location to the named service account, creating the account with ``roles`` if the
        tenant has none of that name — the identity contributor's write, for a channel's
        administration. :class:`~rb2.core.identity.LinkRefused` when nothing here keeps service
        accounts, or the contributor will not assign this location."""
        registry = self._service_accounts()
        return await registry.provision_location(
            provider=provider,
            subject=subject,
            tenant_key=tenant_key,
            service_account=service_account,
            roles=list(roles),
            origin_source=origin_source,
        )

    async def update_service_account(
        self,
        *,
        tenant_key: str,
        name: str,
        roles: Sequence[str] | None = None,
        disabled: bool | None = None,
    ) -> ServiceAccount | None:
        """Change a service account's roles or disabled bit; ``None`` for an unknown name."""
        return await self._service_accounts().update_service_account(
            tenant_key=tenant_key, name=name, roles=list(roles) if roles is not None else None, disabled=disabled
        )

    @property
    def creates_locations(self) -> bool:
        """Whether the identity contributor offers create-only location assignment — what
        an automatic location policy needs; manual administration never does."""
        chain = self.linked_identities
        return bool(chain) and isinstance(chain[0], LocationCreation)

    async def create_location_if_absent(
        self,
        *,
        provider: str,
        subject: str,
        tenant_key: str,
        service_account: str,
        roles: Sequence[str],
        creation_key: str,
        origin_source: str | None = None,
    ) -> LocationCreated:
        """Assign a location only when it has no assignment, never changing one it has
        (:class:`~rb2.core.identity.LocationCreation`). :class:`LinkRefused` when the
        contributor does not offer it — the automatic policy then refuses, and manual enabling,
        which goes through :meth:`provision_location`, is untouched."""
        chain = self.linked_identities
        if not chain or not isinstance(chain[0], LocationCreation):
            raise LinkRefused(
                "The identity extension on this server cannot assign a location without changing an existing "
                "one, so locations are enabled by an operator only."
            )
        return await chain[0].create_location_if_absent(
            provider=provider,
            subject=subject,
            tenant_key=tenant_key,
            service_account=service_account,
            roles=list(roles),
            creation_key=creation_key,
            origin_source=origin_source,
        )

    async def location_account(self, provider: str, subject: str) -> ServiceAccount | None:
        """The service account ``(provider, subject)`` is assigned to, or ``None`` — never assigned, or
        no contributor here keeps service accounts."""
        chain = self.linked_identities
        registry = chain[0] if chain and isinstance(chain[0], ServiceAccounts) else None
        return await registry.location(provider, subject) if registry is not None else None

    async def service_accounts(self, tenant_key: str) -> Sequence[ServiceAccount]:
        """Every service account of a tenant — nothing when no contributor here keeps them."""
        chain = self.linked_identities
        registry = chain[0] if chain and isinstance(chain[0], ServiceAccounts) else None
        return await registry.service_accounts(tenant_key) if registry is not None else ()

    def service_account_keys(self) -> ServiceAccountKeys | None:
        """The identity contributor's service account keys, or ``None`` when nothing here
        keeps them — a channel then says so rather than offering to mint one."""
        chain = self.linked_identities
        return chain[0] if chain and isinstance(chain[0], ServiceAccountKeys) else None

    async def mint_service_account_key(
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
        """Mint a key for the named service account, creating the account with ``roles`` when the
        tenant has none of that name — the identity contributor's write, for a channel's
        administration. The secret is in the answer and nowhere else.
        :class:`~rb2.core.identity.LinkRefused` when nothing here keeps keys."""
        keys = self.service_account_keys()
        if keys is None:
            raise LinkRefused("No identity extension on this server keeps service account keys.")
        return await keys.mint_key(
            tenant_key=tenant_key,
            service_account=service_account,
            label=label,
            resource=resource,
            by=by,
            roles=list(roles),
            origin_source=origin_source,
        )

    async def direct_scopes(self, principal: Principal) -> DirectScopes | None:
        """What ``principal`` holds directly — its grants and its denies, apart from what its roles
        confer — through the scope source (:class:`~rb2.core.scopes.ScopeAdministration`).
        ``None`` when nothing here records direct scopes."""
        source = self._scope_administration()
        if source is None:
            return None
        return await source.direct_scopes(principal.tenant_key, principal.user_id, self.db)

    async def update_direct_scopes(
        self,
        principal: Principal,
        *,
        granted: Sequence[str] | None = None,
        denied: Sequence[str] | None = None,
    ) -> DirectScopes | None:
        """Replace ``principal``'s direct grants, denies, or both — a half left ``None`` is kept as
        it is — in one transaction; ``None`` when nothing here records direct scopes. A scope the
        source does not know, or one both granted and denied, is its ``ValueError``, and nothing is
        written."""
        source = self._scope_administration()
        if source is None:
            return None
        return await source.update_direct_scopes(
            principal.tenant_key,
            principal.user_id,
            self.db,
            granted=list(granted) if granted is not None else None,
            denied=list(denied) if denied is not None else None,
        )

    async def explain_scopes(self, principal: Principal) -> list[ScopeProvenance] | None:
        """Why ``principal`` holds each scope, as the scope source itself says
        (:class:`~rb2.core.scopes.ScopeExplanation`) — ``None`` when it does not say."""
        source = self._scope_source
        if not isinstance(source, ScopeExplanation):
            return None
        return list(await source.explain_scopes(principal, self.db))

    async def role_names(self, tenant_key: str) -> frozenset[str] | None:
        """The roles the scope source knows in ``tenant_key`` — the ones that can confer anything;
        ``None`` when nothing here can say."""
        source = self._scope_administration()
        return await source.role_names(tenant_key, self.db) if source is not None else None

    def _scope_administration(self) -> ScopeAdministration | None:
        source = self._scope_source
        return source if isinstance(source, ScopeAdministration) else None

    def _service_accounts(self) -> ServiceAccounts:
        # The contributor alone — the first resolver, as for links. The hatch tells nobody apart, so it
        # keeps no service accounts; with no contributor that keeps them, enabling a location is an
        # honest refusal.
        chain = self.linked_identities
        if not chain or not isinstance(chain[0], ServiceAccounts):
            raise LinkRefused(
                "No identity extension on this server keeps service accounts, so a shared location cannot be enabled."
            )
        return chain[0]

    def _linker(self) -> LinkedIdentities:
        # Links go to the contributor alone — the first resolver. The hatch, when installed, is last
        # and refuses to link on its own account, so with no contributor at all the answer is the
        # same honest refusal rather than a silently dropped write.
        chain = self.linked_identities
        if not chain:
            raise LinkRefused("No identity extension is installed on this server, so there is no account to link to.")
        return chain[0]

    # --- the turn --------------------------------------------------------------------------------

    async def _resolve_capabilities(self, ctx: TurnContext, db: Database, space: AgentSpace) -> Capability:
        """Every extension's capability for this turn, merged in the agent's extension order; a
        raising provider is dropped."""
        parts: list[tuple[str, Capability]] = []
        for ext_id, provider in space.capability_providers:
            try:
                parts.append((ext_id, await provider.for_turn(ctx, db)))
            except Exception:
                logger.exception(
                    "capability provider %r failed — its tools and context are dropped this turn (conversation=%s)",
                    ext_id,
                    ctx.conversation_id,
                )
        return merge_capabilities(parts)

    async def _run_after_reply(
        self, reply: AfterReply, emit: Callable[[BaseEvent], Awaitable[None]], calls: list[dict]
    ) -> None:
        """Run every after-reply producer concurrently under the epilogue budget, emitting each
        producer's events as it finishes. Best-effort: a producer that raises is logged
        and skipped; on expiry the unfinished ones are dropped. Their model calls collect in
        ``calls``, billed to the turn once it is committed."""
        token = bind_llm_call_sink(calls.extend)

        async def produce(producer: AfterReplyProducer) -> None:
            try:
                for event in (await producer(reply)) or []:
                    await emit(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("after-reply producer failed (conversation=%s)", reply.conversation_id)

        try:
            await asyncio.wait_for(
                asyncio.gather(*(produce(producer) for producer in self.after_reply)),
                timeout=self.epilogue_budget_s,
            )
        except asyncio.TimeoutError:  # noqa: UP041 — not TimeoutError's alias before Python 3.11
            logger.warning(
                "after-reply budget exceeded (%.1fs); dropped the rest (conversation=%s)",
                self.epilogue_budget_s,
                reply.conversation_id,
            )
        finally:
            reset_llm_call_sink(token)

    def _bill_late(
        self, db: Database, sdk: str, tenant_id: str, conversation_id: str, turn_index: int, rows: list[dict]
    ) -> None:
        """Append model calls recorded after the commit to the committed turn, in a short write of
        their own on a task ``drain`` joins."""
        task = asyncio.create_task(self._write_late_calls(db, sdk, tenant_id, conversation_id, turn_index, rows))
        self._late_bills.add(task)
        task.add_done_callback(self._late_bills.discard)

    @staticmethod
    def _append_late_calls(
        txn: WriteView, db: Database, sdk: str, tenant_id: str, conversation_id: str, turn_index: int, rows: list[dict]
    ) -> None:
        store = AguiStore(db, sdk=sdk)
        with store.turn_in(txn, tenant_id, conversation_id):
            store.append_llm_calls(tenant_id, conversation_id, turn_index, rows)

    @staticmethod
    async def _write_late_calls(
        db: Database, sdk: str, tenant_id: str, conversation_id: str, turn_index: int, rows: list[dict]
    ) -> None:
        try:
            with db.claim_scope(None):
                await db.awrite(
                    lambda txn: AgentRuntime._append_late_calls(
                        txn, db, sdk, tenant_id, conversation_id, turn_index, rows
                    ),
                    CORE.module_id,
                    replicate=Context(tenant_id, conversation_id),
                )
        except ConversationErasedError:
            _log_dropped_on_erasure(rows, conversation_id)
        except Exception:
            logger.exception(
                "could not record %d model call(s) after commit (conversation=%s)", len(rows), conversation_id
            )

    async def run_turn(
        self,
        principal: Principal,
        run_input: RunAgentInput,
        *,
        channel: str,
        adapter: AgentAdapter | None = None,
        on_wait: Callable[[], None] | None = None,
        speaker: Speaker | None = None,
    ) -> TurnHandle:
        """Authorize and start a turn, retaining admission until its task finishes.

        A trusted channel may supply a turn-local adapter. It is never added to
        the public adapter registry; access checks, hooks, persistence and cancellation remain
        the same. The registered agent name in forwarded properties still identifies the turn, and
        it may not be an extension's reserved sdk.

        ``on_wait`` is called, once, when an authorized turn starts waiting for the previous turn
        of its conversation to finish committing — a channel may tell its writer so.

        ``speaker`` is who spoke the turn when that is not the principal it runs as: the
        person behind a location's message. It is recorded on the turn's user message and handed to the
        agent; nothing is authorized by it. A location principal's turn must name one — a turn nobody
        spoke is not something a location does.
        """
        if principal.is_service_account and speaker is None:
            raise ValueError("a location's turn names the person who spoke it (speaker=...)")
        if adapter is not None:
            forwarded = run_input.forwarded_props
            if not isinstance(forwarded, dict) or forwarded.get("agent") != adapter.sdk:
                raise ValueError("A turn-local adapter must match the requested agent name")
            self._refuse_reserved({adapter.sdk: adapter})
        if self._closing:
            raise RuntimeClosing
        self.db
        if not run_input.thread_id:
            run_input = run_input.model_copy(update={"thread_id": new_id()})
        return await self._start_turn(
            principal, run_input, channel=channel, claimed=False, adapter=adapter, on_wait=on_wait, speaker=speaker
        )

    async def _start_turn(
        self,
        principal: Principal,
        run_input: RunAgentInput,
        *,
        channel: str,
        claimed: bool,
        adapter: AgentAdapter | None = None,
        on_wait: Callable[[], None] | None = None,
        speaker: Speaker | None = None,
    ) -> TurnHandle:
        """Start one agent turn for ``principal`` and return its handle.

        Only the trailing user message of ``run_input`` is read; the conversation is
        ``run_input.thread_id`` (a fresh id when absent — the caller chooses its own opaque thread
        ids). ``channel`` is the id of the channel admitting this turn, recorded with it.

        Authorization happens here, before anything runs: a thread the caller may not write to is
        refused with a ``not_found`` RUN_ERROR on the handle (a read grantee already knows the
        conversation exists, so there is nothing to conceal, and "not found" is the code clients
        already handle). A conversation with a turn already in flight raises
        :class:`ConversationBusy` — unless that turn is only committing, which is waited for.
        Everything past that point — the adapter stream, persistence,
        the epilogue — runs on a task of its own, reachable only through the handle.
        """
        tenant_id = principal.tenant_key
        conversation_id = run_input.thread_id or new_id()
        db = self.db

        store = AguiStore(db)
        row = await store.aget_conversation(tenant_id, conversation_id)
        author: tuple[str, str | None] | None = None  # set only when a write grantee, not the owner, is replying
        authorized_owner: str | None = None  # the conversation's owner, when that is not the writer
        if row is not None:
            owned = owned_by(row["user_id"], principal.user_id, allow_null_owner=principal.anonymous)
            if principal.anonymous:
                permission = Permission.WRITE if owned else Permission.NONE
            else:
                permission = await asyncio.to_thread(
                    self.access.permission, db, principal, conversation_id, is_owner=owned
                )
            if not permission.can_write:
                # Someone reusing a thread_id they may not write to — either not theirs at all, or
                # shared with them read-only. Both refuse identically. Getting get_conversation to
                # stay tenant-only (not owner-filtered) matters here — an owner-filtered None would
                # look identical to "brand new," and ensure_conversation's ON CONFLICT DO NOTHING
                # would then silently append this turn into the real row under the wrong assumed
                # sdk instead of refusing outright.
                return TurnHandle._refused(
                    conversation_id, RunErrorEvent(message="conversation not found", code="not_found")
                )
            if not owned:
                # A write grantee replying in someone else's conversation: stamp the turn with who
                # wrote it, so replay doesn't attribute it to whoever is reading. Looked up only
                # on this branch — the owner's own turns need no author (absent means "the owner"),
                # which keeps the common single-writer path at zero extra queries.
                names = await self._user_names([principal.user_id])
                author = (principal.user_id, names.get(principal.user_id) or principal.email)
                # The persist re-checks ownership under the row lock; tell it whose conversation
                # this turn was authorized against, or it would read as an ownership violation
                # and silently drop the grantee's turn.
                authorized_owner = row["user_id"]

        if not claimed:
            # The predecessor's claim closes in a done-callback registered before this wait's own,
            # so it is released by the time the wait returns.
            await self._await_previous_commit(tenant_id, conversation_id, on_wait)
            claim = await db.aclaim_conversation(tenant_id, conversation_id)
            if claim is None:
                raise ConversationBusy(conversation_id)
            try:
                # Re-read and re-authorize after admission: the preceding run may have
                # committed between the initial access check and acquiring the claim.
                with db.claim_scope(claim):
                    handle = await self._start_turn(
                        principal,
                        run_input,
                        channel=channel,
                        claimed=True,
                        adapter=adapter,
                        on_wait=on_wait,
                        speaker=speaker,
                    )
            except BaseException:
                claim.close()
                raise
            if handle._task is None:
                claim.close()
            else:

                def release_claim(_task: asyncio.Task) -> None:
                    claim.close()
                    # Includes cancellation before the producer's first instruction.
                    self.active_turns.release(tenant_id, conversation_id)
                    if _task.cancelled():
                        with contextlib.suppress(asyncio.QueueFull):
                            handle._queue.put_nowait(_STREAM_DONE)

                handle._task.add_done_callback(release_claim)
            return handle

        # A write-shared conversation has more than one possible author, so two turns can now
        # race. Persistence itself is safe (seq allocation and the memory journal's base-seq
        # re-check both run inside the turn's write transaction), but two agent runs reasoning
        # over the same memory concurrently would interleave into nonsense. Refuse the second
        # rather than queue it: the writer can see the other person is mid-reply and try again,
        # which is honest, where a silent wait behind an arbitrarily long agent run is not.
        # Released in the producer's finally, so a cancelled turn never strands the claim.
        #
        # Outside the `row is not None` branch on purpose: two calls carrying the same *fresh*
        # thread_id (a double-submit, or a client retrying a request whose response it never
        # saw) both find no row, and would otherwise both run an agent over the same memory and
        # race to create the conversation. The gate keys on the id, not on the row, so it
        # serialises them exactly as it does two turns of an existing conversation.
        if not self.active_turns.try_acquire(tenant_id, conversation_id):
            raise ConversationBusy(conversation_id)

        queue: asyncio.Queue = asyncio.Queue(maxsize=_STREAM_QUEUE_MAXSIZE)
        delivery = _Delivery(queue)
        handle = TurnHandle(conversation_id, queue, delivery)
        task = asyncio.create_task(
            self._produce_turn(
                principal,
                run_input,
                conversation_id,
                row,
                author,
                authorized_owner,
                channel,
                queue,
                delivery,
                adapter,
                speaker,
            )
        )
        handle._task = task
        self._owned_runs.add(task)
        task.add_done_callback(self._owned_runs.discard)
        _inflight_runs[task] = delivery
        task.add_done_callback(lambda done: _inflight_runs.pop(done, None))
        key = (tenant_id, conversation_id)
        self._turns[key] = (task, delivery)

        def forget_turn(done: asyncio.Task) -> None:
            if key in self._turns and self._turns[key][0] is done:
                del self._turns[key]

        task.add_done_callback(forget_turn)
        return handle

    async def _await_previous_commit(
        self, tenant_id: str, conversation_id: str, on_wait: Callable[[], None] | None
    ) -> None:
        """Wait for the conversation's previous turn when it is only committing.

        A turn whose reply was delivered still holds the conversation while its persistence
        policy, persist and after-commit hooks run; the next turn of the conversation waits for
        that (up to ``ADMISSION_WAIT_S``) rather than being refused, and the previous turn's
        after-reply producers stop — the writer has moved on. A turn still replying, a second
        waiter, or a commit outlasting the wait leaves the claim to refuse as before.
        """
        key = (tenant_id, conversation_id)
        previous = self._turns.get(key)
        if previous is None or key in self._waiting:
            return
        task, delivery = previous
        if task.done() or delivery.finished_at is None:
            return
        self._waiting.add(key)
        stop = asyncio.Event()
        _admission_stops[stop] = self
        stopped = asyncio.ensure_future(stop.wait())
        try:
            delivery.superseded = True  # also covers after-reply work not started yet
            delivery.stop_after_reply()
            if on_wait is not None:
                on_wait()
            await asyncio.wait({task, stopped}, timeout=ADMISSION_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
            del _admission_stops[stop]
            self._waiting.discard(key)
        if stop.is_set() or self._closing:
            # Shutdown began while this turn waited: starting it now would outlive the drain.
            raise RuntimeClosing

    async def _assign_agent(
        self,
        principal: Principal,
        conversation_id: str,
        channel: str,
        sdk: str,
        adapter: AgentAdapter,
        *,
        explicit: bool,
    ) -> tuple[str, AgentAdapter]:
        """Ask the agent-assignment contributor which agent a new conversation gets.

        Advisory: no contributor, a switched-off one, an unregistered answer, a failure or a late
        answer all keep ``(sdk, adapter)``. Never raises but on cancellation."""
        if self._assignment is None:
            return sdk, adapter
        ext_id, assigner = self._assignment
        try:
            if ext_id in await self.switched_off():
                return sdk, adapter
            request = AgentRequest(
                principal=principal,
                tenant_id=principal.tenant_key,
                conversation_id=conversation_id,
                requested=sdk,
                explicit=explicit,
                agents=tuple(self.adapters),
                channel_id=channel,
            )
            assigned = await asyncio.wait_for(assigner.assign(self.db, request), ASSIGNMENT_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("agent assignment by %s timed out (conversation=%s)", ext_id, conversation_id)
            return sdk, adapter
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("agent assignment by %s failed (conversation=%s)", ext_id, conversation_id)
            return sdk, adapter
        if assigned is None or assigned == sdk:
            return sdk, adapter
        chosen = self.adapters.get(assigned)
        if chosen is None:
            logger.warning("agent assignment by %s named unregistered agent %r — kept %r", ext_id, assigned, sdk)
            return sdk, adapter
        return assigned, chosen

    async def _produce_turn(
        self,
        principal: Principal,
        payload: RunAgentInput,
        conversation_id: str,
        row: dict | None,
        author: tuple[str, str | None] | None,
        authorized_owner: str | None,
        channel: str,
        queue: asyncio.Queue,
        delivery: _Delivery,
        adapter: AgentAdapter | None = None,
        speaker: Speaker | None = None,
    ) -> None:
        """Run one agent turn to completion and record it, pushing typed events onto ``queue``.

        Runs as its own task (see ``run_turn``) so the handle's ``cancel()`` can stop it cleanly:
        ``except CancelledError`` tears the adapter stream down and records the interrupted turn as
        ``status='cancelled'``. Because this is a plain one-shot task cancellation (not a consumer's
        re-delivering cancel scope), the ``aclose`` and persist awaits that follow complete. The
        conversation's gate was acquired by ``run_turn`` and is released here, whatever happens.
        """
        tenant_id = principal.tenant_key
        db = self.db
        ctx: TurnContext | None = None
        buffered: list[dict] = []
        log_only_count = 0  # the log-only records at the head of `buffered`, never streamed
        user = None
        error: Exception | None = None
        cancelled = False  # the run was torn down mid-stream — drives the recorded status
        consumer_gone = False  # the consumer cancelled us (any point) — drives end-of-stream signalling
        # Set from the moment the stream ends until the turn is written, so a replay waits for it.
        saving: asyncio.Future | None = None
        started = time.perf_counter()
        turn_index: int | None = None  # set once the turn is committed
        streamed = 0  # events put on the stream — the positions `delivery.count` is compared against
        # A content-free marker this writer's previous turn left when its commit failed unwatched —
        # theirs to hear about, not a co-author's (the rule on whose business it is).
        marker = (row or {}).get(UNSAVED_TURN_KEY) or {}
        unsaved_notice = bool(marker) and marker.get("user_id") in (None, principal.user_id)
        notice_sent = False
        hooks_started = False  # before_turn hooks may have begun work for this turn
        after_commit_reached = False
        abandoned = False

        def abandon() -> None:
            """Tell the hooks, once, that this turn will not reach after_commit."""
            nonlocal abandoned
            if abandoned or not hooks_started or after_commit_reached:
                return
            assert ctx is not None  # hooks_started requires a turn context
            abandoned = True
            for _ext_id, hooks in space.turn_hooks:  # bound before hooks_started is set
                try:
                    hooks.on_turn_abandoned(ctx)
                except Exception:
                    logger.exception("turn-abandoned hook failed (conversation=%s)", conversation_id)

        async def emit(event: BaseEvent) -> None:
            nonlocal streamed
            if delivery.detached:
                return  # nobody reads the stream any more
            streamed += 1
            await queue.put(event)

        try:
            # The conversation's SDK is pinned on first contact: agent memory is not portable
            # across SDKs, so a later `forwardedProps.agent` cannot re-route an old conversation.
            forwarded = payload.forwarded_props if isinstance(payload.forwarded_props, dict) else {}
            requested = forwarded.get("agent") or default_agent() or next(iter(self.adapters), None)
            bound = adapter is not None  # a channel handed its own adapter; nothing to assign
            if row is None and requested is None:
                await emit(RunErrorEvent(message="no agents registered", code="unknown_agent"))
                return
            sdk = row["sdk"] if row else str(requested)
            if sdk in self._reserved_sdks:
                # Before any adapter is looked up: a reserved sdk marks a conversation no
                # agent may continue, whatever is registered. The caller was already authorized to
                # write here, so the code tells them nothing they could not read.
                await emit(RunErrorEvent(message="this conversation is read-only", code="read_only"))
                return
            if adapter is not None and adapter.sdk != sdk:
                await emit(RunErrorEvent(message="conversation adapter mismatch", code="adapter_mismatch"))
                return
            adapter = adapter or self.adapters.get(sdk)
            if adapter is None and row is None and not forwarded.get("agent") and self.adapters:
                # No explicit selection and the env default isn't served here (e.g. a RagbitsApp
                # with its own registry): the first registered agent is the default.
                sdk, adapter = next(iter(self.adapters.items()))
            if adapter is None:
                await emit(RunErrorEvent(message=f"unknown agent adapter: {sdk}", code="unknown_agent"))
                return
            if row is None and not bound:
                # First contact, and no channel bound the adapter itself: the one agent-assignment
                # contributor may pin this conversation to another registered agent.
                sdk, adapter = await self._assign_agent(
                    principal, conversation_id, channel, sdk, adapter, explicit=bool(forwarded.get("agent"))
                )
            # This agent's agent space: which hooks run, which capabilities merge,
            # in the order the agent declared. `sdk` is the adapters key — the registered name.
            # Narrowed once, here, by the feature flags, so every phase of this turn —
            # before_turn, capabilities, turn_scope, on_turn_error, in_commit, after_commit — sees
            # one decision even if an operator switches an extension mid-turn.
            # The roster already accounts for static availability, including compatibility hooks.
            space = self.agent_space(sdk).without(await self._flagged_off())

            blobs = RecordBlobStore(db)
            ctx = TurnContext(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                run_input=payload,
                principal=principal,
                owner_user_id=authorized_owner,
                blob_store=blobs,
                channel_id=channel,
                agent_name=sdk,
                speaker=speaker,
                parent_conversation_id=await _turn_parent(
                    db, tenant_id, conversation_id, row, forwarded.get(PARENT_CONVERSATION_PROP), principal.user_id
                ),
            )
            policy = memory_policy_of(adapter)
            if row:
                ctx.session_id = row["provider_session_id"]
                framework = getattr(adapter, "framework", None)
                journal = MemoryJournalStore(db, self.memory_cipher)
                try:
                    if policy is MemoryPolicy.JOURNALLED:
                        if ctx.session_id:
                            raise MemoryFormatMismatch
                        materialized = await journal.amaterialize(tenant_id, conversation_id, expected_sdk=framework)
                        if materialized is not None:
                            ctx.memory, ctx.journal_base_seq = materialized
                    elif framework and not ctx.session_id and await journal.has_memory(tenant_id, conversation_id):
                        raise MemoryFormatMismatch
                except MemoryFormatMismatch:
                    await emit(
                        RunErrorEvent(
                            message="This conversation uses a different agent memory format. Start a new conversation.",
                            code="memory_format_mismatch",
                        )
                    )
                    return
            if policy is MemoryPolicy.SELF_MANAGED:
                # The SDK mirrors transcript entries *during* the run, each append its own small
                # write transaction — necessarily outside the turn's persist transaction (they
                # happen while the agent is still streaming), which is why the dropped-turn path
                # keeps a compensating cleanup for these rows.
                ctx.session_store = RedbSessionStore(db, tenant_id, conversation_id)

            if getattr(adapter, "single_use_resumes", False):
                ctx.pending_resumes = {}

            user = last_user_message(payload)
            parts = (
                attachment_parts(payload) if user else replayed_attachment_parts(payload) if is_resume(payload) else []
            )
            if parts and not self.uploads_enabled:
                await emit(RunErrorEvent(message="Uploads are disabled", code="uploads_disabled"))
                return
            # Resume files come from replayed history. Apply the same caps before any
            # storage or adapter call, but only persist attachments on a new message.
            rejection = reject_attachments(parts, self.upload_limits)
            if rejection is None and user:
                # A new message's files must be ones the serving adapter can hand its SDK: refused
                # here, before dehydration writes a blob, rather than dropped or failed mid-stream.
                # A resume is exempt: its files were admitted with the message they rode, and the
                # adapter reads them from replayed history, not as this turn's input.
                served = adapter.adapter_for(channel) if isinstance(adapter, ChannelRoutedAdapter) else adapter
                rejection = reject_attachment_kinds(parts, attachment_kinds_of(served))
            if rejection is not None:
                message, code = rejection
                await emit(RunErrorEvent(message=message, code=code))
                return
            if user:
                # Uploaded files are dehydrated to tenant blob refs so the log carries references,
                # not base64 (*Blob* in `core/CONTEXT.md`); the live model still sees the inline bytes via the
                # adapter's run_input. Done off-thread — dehydration writes blob rows. The stored
                # refs land on ctx.blob_refs so _persist_turn links them to this conversation —
                # that link is what entitles the owner to download them later (read_blob).
                attachments, stored_refs = await asyncio.to_thread(dehydrate_attachments, parts, blobs, tenant_id)
                ctx.blob_refs.extend(stored_refs)
                # The log-only record of the turn's input — never streamed back (the client
                # already displays what it typed), but replay needs it.
                buffered.append(
                    event_to_wire(
                        user_message_event(
                            *user,
                            attachments=attachments or None,
                            author=author,
                            speaker=speaker.as_record() if speaker is not None else None,
                        )
                    )
                )
            elif is_resume(payload):
                if ctx.pending_resumes is not None:
                    entries = payload.resume or []
                    # v1 can only authorize the exact proposed call. Never silently execute the
                    # original arguments when a client thought it was approving an edited call.
                    edited = any(isinstance(e.payload, dict) and "editedArgs" in e.payload for e in entries)
                    issued = (
                        None
                        if edited
                        else await asyncio.to_thread(
                            AguiStore(db).claim_resumes,
                            tenant_id,
                            conversation_id,
                            principal.user_id,
                            [e.interrupt_id for e in entries],
                        )
                    )
                    if not issued:
                        await emit(RunErrorEvent(message="No matching pending approval batch.", code="invalid_resume"))
                        return
                    # Only the adapter receives SDK ids. Persist the client's actual card ids below.
                    ctx.run_input = payload.model_copy(
                        update={
                            "resume": [e.model_copy(update={"interrupt_id": issued[e.interrupt_id]}) for e in entries]
                        }
                    )
                # What the resume answered is stored, log-only like the user message: replay needs it
                # to show those interrupts as decided rather than pending again.
                if (decisions := resume_decisions_event(payload)) is not None:
                    buffered.append(event_to_wire(decisions))
            log_only_count = len(buffered)

            if row is None:
                # First contact: register the conversation before a single token streams, so a client
                # acting on this reply finds a conversation to act on. Only when the
                # row is missing — on a continuation there is nothing to create, and skipping keeps
                # the common path free of an extra lock round-trip. `adapter.sdk` (not the registry
                # key) is what _persist_turn pins, and the pin lands on whichever INSERT wins the
                # first insert, so both paths must name it identically or a continuation would
                # look up an sdk that was never registered.
                await asyncio.to_thread(
                    _register_conversation,
                    db,
                    adapter.sdk,
                    ctx,
                    user[1] if user and not self.defer_title else None,
                )

            # Pre-stream extension hooks (e.g. the annotations extension's `before`-phase classify).
            # Best-effort: a failure here must never break or fail the turn. Awaited on the loop,
            # so a hook's async work aborts mid-flight if the consumer cancels during this
            # pre-response step.
            ctx.user_text = user[1] if user else None
            # Model calls billed to this turn from here to the persist (rb2.record_llm_calls):
            # a before_turn classify, a title generator, a sub-agent, and any task they
            # spawn, since tasks copy the binding. Kept apart from ctx.llm_calls, which an adapter
            # may assign whole at finalize, and joined to it just before the persist.
            recorded_calls: list[dict] = []
            calls_token = bind_llm_call_sink(recorded_calls.extend)
            # A configured settings extension may be excluded by the roster or a
            # flag. Never substitute unvalidated client input for a missing hook.
            if SETTINGS_EXTRA_KEY in self.extensions:
                ctx.extras[SETTINGS_EXTRA_KEY] = {"values": {}}
            hooks_started = True
            for _ext_id, hooks in space.turn_hooks:
                try:
                    await hooks.before_turn(ctx, db)
                except Exception:
                    logger.exception("before-turn hook failed (conversation=%s)", conversation_id)
            # Then what the model gets: every extension's capability for this turn, resolved after
            # the hooks (a provider may read what its own before_turn stashed) and merged in the
            # agent's extension order onto the one field adapters read.
            # Same rule as the hooks: a provider that raises is dropped, never the turn.
            ctx.capabilities = await self._resolve_capabilities(ctx, db, space)

            agen = adapter.stream(ctx)
            # The turn's identity and capability set, readable ambiently from agent code
            # (rb2.current_context() / rb2.current_capabilities()) — set here, once for every
            # adapter shape, so bring-your-own-agent tools get them too.
            context_token = set_turn_context(user_context_from(ctx))
            capabilities_token = set_turn_capabilities(ctx.capabilities)
            # What agent code emits mid-turn (rb2.emit_event): streamed and logged by
            # this loop as soon as it is emitted — while the tool that emitted it is still running
            # — and always ahead of the next adapter event, so it lands before
            # RUN_FINISHED on every adapter without one of them knowing.
            outbox = TurnEvents(thread_id=payload.thread_id, run_id=payload.run_id)
            outbox_token = set_turn_events(outbox)
            outbox_ready = wake_on_push(outbox)
            # What a tool cited (rb2.cite_document). Unlike the outbox these do not stream
            # when pushed: they are bound below, as each assistant message starts.
            citations = TurnCitations()
            citations_token = set_turn_citations(citations)
            # The adapter loop and the outbox flusher below take turns on the stream: an event and
            # what was emitted ahead of it are logged and streamed in one order.
            emitting = asyncio.Lock()
            terminal_seen = False

            async def flush_outbox() -> None:
                for emitted in outbox.take():
                    if terminal_seen:
                        logger.warning(
                            "dropped %s emitted after the run finished (conversation=%s)", emitted.name, conversation_id
                        )
                        continue
                    buffered.append(event_to_wire(emitted))
                    await emit(emitted)

            def drop_citations(reason: str) -> None:
                dropped = len(citations.take())
                if dropped:
                    logger.warning(
                        "dropped %d document source(s): %s (conversation=%s)", dropped, reason, conversation_id
                    )

            async def flush_citations(message_id: str) -> None:
                """File everything cited so far under ``message_id`` — the answer that just started.

                A citation never fails the answer it was meant to support: where it cannot be bound
                it is dropped, and never moved onto whichever answer comes next.
                """
                if terminal_seen:  # the outbox's rule: nothing joins a run that has finished
                    drop_citations("the run had already finished")
                    return
                if not message_id.strip():  # `document_source_event` refuses a blank id
                    drop_citations("the assistant message carrying them has a blank id")
                    return
                for cited in citations.take():
                    source = document_source_event(cited.document_id, message_id, cited.title, metadata=cited.metadata)
                    buffered.append(event_to_wire(source))
                    await emit(source)

            async def stream_outbox() -> None:
                # While the adapter is busy — a tool call in flight, a sub-agent running inside it —
                # it yields nothing, and what its tools emit must still reach the user.
                while True:
                    await outbox_ready.wait()
                    outbox_ready.clear()
                    async with emitting:
                        await flush_outbox()

            # Extension turn scopes (e.g. an observability span) wrap the whole stream so their
            # duration is the turn's latency; ctx outputs (usage, model) are filled by exit time.
            with contextlib.ExitStack() as turn_scopes:
                for _ext_id, hooks in space.turn_hooks:
                    turn_scopes.enter_context(hooks.turn_scope(ctx))
                flusher = asyncio.ensure_future(stream_outbox())
                try:
                    async for event in agen:
                        async with emitting:
                            # What a resume answered is the runtime's record, never an agent's: one
                            # yielded under that name would mark cards the user never answered.
                            if isinstance(event, CustomEvent) and event.name == RESUME_DECISIONS_EVENT:
                                logger.warning(
                                    "dropped an agent-emitted %s event (conversation=%s)", event.name, conversation_id
                                )
                                continue
                            await flush_outbox()
                            # An adapter may *yield* a terminal RUN_ERROR instead of raising: the
                            # Pydantic SDK swallows its run exception into an event, and the ragbits
                            # ChatInterface path turns a v1 ``ErrorResponse`` into one. Either way the
                            # turn failed, and without noticing here it would record as `active` and
                            # collect post-commit hooks and an epilogue for a reply that never landed
                            # (the error would be on the wire but nowhere else). The adapter's message
                            # is on the wire, so this only classifies — it does not emit a second error
                            # event.
                            if isinstance(event, RunErrorEvent) and error is None:
                                error = AdapterReportedError(event.message or "the agent run failed")
                                for _ext_id, hooks in space.turn_hooks:
                                    try:
                                        hooks.on_turn_error(ctx, error)
                                    except Exception:
                                        logger.exception("turn-error hook failed (conversation=%s)", conversation_id)
                            if isinstance(event, RunFinishedEvent) and ctx.pending_resumes is not None:
                                # The same v1 call can be requested on a later turn. A delayed
                                # answer to its old card must never authorize the new request.
                                for interrupt in getattr(event.outcome, "interrupts", None) or []:
                                    public_id = new_id()
                                    ctx.pending_resumes[public_id] = interrupt.id
                                    interrupt.id = public_id
                            buffered.append(event_to_wire(event))
                            # A terminal event can reach the browser before the adapter finishes and the
                            # turn is written; a reload in between must wait for the write, not miss it.
                            if saving is None and isinstance(event, RunFinishedEvent | RunErrorEvent):
                                saving = self._begin_save(tenant_id, conversation_id)
                            if isinstance(event, RunFinishedEvent | RunErrorEvent):
                                terminal_seen = True
                            await emit(event)  # backpressure: a slow consumer paces the run
                            # The answer has started, so its sources have an id to name. After its
                            # START, never before, so a replay shows the answer carrying its sources.
                            if isinstance(event, TextMessageStartEvent) and event.role == "assistant":
                                await flush_citations(event.message_id)
                            if isinstance(event, RunFinishedEvent) and error is None:
                                # From the moment the consumer takes this, the reply is whole and the
                                # rest of the turn is its commit.
                                delivery.finished_at = streamed
                            elif isinstance(event, RunStartedEvent) and unsaved_notice and not notice_sent:
                                # The previous turn's commit failed after its writer had gone.
                                # Logged like any streamed event, so a delivered prefix stays aligned.
                                notice_sent = True
                                notice = CustomEvent(
                                    name=TURN_NOT_SAVED_EVENT, value={"message": PREVIOUS_TURN_NOT_SAVED_MESSAGE}
                                )
                                buffered.append(event_to_wire(notice))
                                await emit(notice)
                except asyncio.CancelledError:
                    # The consumer cancelled us. Fall through to the aclose below (deterministic
                    # teardown — e.g. the Claude subprocess is terminated) and record the
                    # interrupted turn. Caught, not re-raised, so this task's single teardown+persist runs.
                    # A reply the consumer already took whole is not an interrupted one.
                    cancelled = not delivery.reply_delivered
                    consumer_gone = True
                except Exception as exc:  # surface as an AG-UI run error, then record the failed turn
                    if error is not None:
                        # The adapter already reported this turn's failure by yielding a terminal
                        # RUN_ERROR (classified above): hooks fired then, and the client holds the
                        # adapter's own message. Re-running the hooks would double-count the one
                        # failure, and a second error event would contradict the terminal one — so
                        # this raise (generator teardown noise, usually) is logged and nothing more.
                        logger.exception(
                            "agent generator raised after reporting a RUN_ERROR (conversation=%s)", conversation_id
                        )
                    else:
                        error = exc
                        for _ext_id, hooks in space.turn_hooks:
                            try:
                                hooks.on_turn_error(ctx, exc)
                            except Exception:
                                logger.exception("turn-error hook failed (conversation=%s)", conversation_id)
                        if isinstance(exc, RunFailure):  # the application's own, expected failure
                            logger.warning("agent run failed: %s (conversation=%s)", exc.code, conversation_id)
                        else:
                            logger.exception("agent run failed (conversation=%s)", conversation_id)
                        error_event = _run_error_event(exc)
                        buffered.append(event_to_wire(error_event))
                        await emit(error_event)
                finally:
                    # Not awaited: a cancelled flusher stops at its next await, so it adds nothing
                    # to the log past this point, and waiting here could itself be cancelled.
                    flusher.cancel()
                    if saving is None:
                        saving = self._begin_save(tenant_id, conversation_id)
                    reset_turn_capabilities(capabilities_token)
                    reset_turn_context(context_token)
                    reset_turn_citations(citations_token)
                    drop_citations("the turn produced no assistant message to carry them")
                    reset_turn_events(outbox_token)
                    if outbox.items:
                        logger.warning(
                            "dropped %d event(s) emitted after the agent's last event (conversation=%s)",
                            len(outbox.items),
                            conversation_id,
                        )
                    # Close the adapter generator chain so each SDK's own cleanup runs now (kill the CLI
                    # subprocess / abort the httpx stream) rather than lingering until GC finalization.
                    try:
                        close_stream = getattr(agen, "aclose", None)
                        if close_stream is not None:
                            await close_stream()
                    except asyncio.CancelledError:
                        # Cancelled while the SDK was tearing down — possibly *after* the stream
                        # completed. suppress(Exception) would let this BaseException unwind past
                        # the persist below, dropping a fully-delivered turn's record; instead fall
                        # into the cancelled bookkeeping so the turn is still a recorded turn —
                        # as an active one when the consumer already took the whole reply.
                        cancelled = cancelled or not delivery.reply_delivered
                        consumer_gone = True
                    except Exception:  # teardown noise must not mask the run's own outcome
                        pass
                    if cancelled:
                        # Before the sink is unbound, so what a hook stops still bills this turn.
                        abandon()
                    # Unbound only after the close: a model call the SDK's teardown finalizes (a
                    # cancelled stream's usage) still bills this turn.
                    reset_llm_call_sink(calls_token)
            # From here a detaching consumer no longer interrupts anything.
            delivery.committing = True
            if notice_sent:
                # Outside the run's error handling on purpose: failing to forget the marker only
                # repeats the notice next turn, it does not fail this one.
                await _remember_unsaved_turn(db, tenant_id, conversation_id, None)

            if cancelled:
                # The adapter's post-stream finalize never ran, so usage is only partial. Memory is
                # whatever the adapter left on the way out: nothing, or — for adapters that record
                # the delivered user message so the next turn can see it — that message alone; the
                # interrupted reply itself never advances memory.
                usage = dict(ctx.usage)
                usage["status"] = "cancelled"
            elif error:
                # The class name only — a stable code for metrics. The full text is in the server log
                # and the client's RUN_ERROR; persisted into `turns` it would outlive erasure (usage
                # rows are tombstoned, not deleted) carrying provider/content fragments.
                usage = dict(ctx.usage)
                usage.update(status="error", error=type(error).__name__)
            elif _is_unharvested(memory_outcome_of(ctx)):
                # The agent function never yielded its result handle, so nothing could be harvested
                # — but it answered the user, and the model call it made cost real tokens. Left
                # alone this commits as status="ok" with zeroed counters: a free, successful turn,
                # which is the one reading that is definitely false. Stamped rather than replaced,
                # the way a cancelled turn is; the counters stay whatever was salvaged (usually
                # nothing) and `cost_usd` is already honestly NULL, because cost comes from
                # llm_calls and this turn has none.
                usage = dict(ctx.usage)
                usage["status"] = TURN_STATUS_UNHARVESTED
            else:
                usage = dict(ctx.usage)
            usage["latency_ms"] = int((time.perf_counter() - started) * 1000)

            if cancelled:
                # Record only the events the consumer actually took, plus the log-only records (the
                # user message or a resume's decisions — buffered first, so they precede the stream).
                # Events still sitting in the bounded queue were produced but never delivered;
                # persisting them would replay content past the user's visible stop point. The
                # consumer has stopped by now (it cancelled us), so `delivery.count` is final and the
                # delivered events are buffered[log_only_count:] in order — a single contiguous prefix.
                events_to_persist = buffered[: log_only_count + delivery.count]
            else:
                events_to_persist = buffered
            # A task still running past this point bills nothing: its rows miss the turn's commit
            # and no later write picks them up.
            ctx.llm_calls = ctx.llm_calls + list(recorded_calls)

            # Persist the turn. A cancel can land *during* this step — the stream has finished
            # but the end-of-stream sentinel isn't queued yet — which cancels this task. The worker
            # runs the whole write transaction in a thread and can't be interrupted; letting the
            # cancellation unwind here would drop the await while the transaction still runs.
            # Shield the worker and await it to completion even under cancellation.
            # It returns the committed turn_index for annotation, or raises when the turn was
            # dropped (the conversation was erased, or a write grant revoked, mid-run).
            dropped = False  # the persist refused to record this turn — the writer has to be told

            async def prepare_and_persist() -> int:
                assert ctx is not None
                title = user[1] if user else None
                if self.persistence_policy is not None:
                    try:
                        extension_keys = getattr(self.persistence_policy, "extension_state_keys", None)
                        policy_state = (
                            ctx.extras
                            if extension_keys is None
                            else {key: ctx.extras[key] for key in extension_keys if key in ctx.extras}
                        )
                        # The policy's own model calls (e.g. a redaction model) bill this turn.
                        prepared_calls: list[dict] = []
                        prepare_token = bind_llm_call_sink(prepared_calls.extend)
                        try:
                            record = await self.persistence_policy.prepare(
                                copy.deepcopy(
                                    TurnRecord(
                                        events_to_persist,
                                        ctx.memory_outcome,
                                        usage,
                                        ctx.llm_calls,
                                        title,
                                        ctx.user_text,
                                        extension_state=policy_state,
                                    )
                                )
                            )
                        finally:
                            reset_llm_call_sink(prepare_token)
                        record.llm_calls = record.llm_calls + prepared_calls
                        if extension_keys is not None:
                            record.extension_state = {
                                **{key: value for key, value in ctx.extras.items() if key not in extension_keys},
                                **record.extension_state,
                            }
                    except Exception:
                        raise PersistencePolicyError("turn content preparation failed") from None
                    title = apply_record(record, ctx, events_to_persist, usage)
                return await asyncio.to_thread(
                    _persist_turn,
                    db,
                    adapter.sdk,
                    payload.run_id,
                    ctx,
                    events_to_persist,
                    usage,
                    title,
                    "cancelled" if cancelled else ("error" if error else "active"),
                    self.memory_cipher,
                    space.turn_hooks,
                    access=self.access,
                )

            # The after-reply producers run beside the commit, not after it: they read the reply,
            # which is final, and their output rides the stream while it is still open.
            after_reply_calls: list[dict] = []
            if self.after_reply and not cancelled and error is None and not (delivery.detached or delivery.superseded):
                reply = AfterReply(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    user_text=ctx.user_text,
                    assistant_text=assistant_text_from_events(events_to_persist),
                    extras=MappingProxyType(ctx.extras),
                )
                delivery.after_reply = asyncio.create_task(self._run_after_reply(reply, emit, after_reply_calls))

            persist = asyncio.ensure_future(prepare_and_persist())
            persist.add_done_callback(lambda _done: _settle(saving))
            try:
                turn_index = await asyncio.shield(persist)
            except (ConversationErasedError, ConversationOwnershipError, PersistencePolicyError):
                # Caught by type, not by the outer `except Exception` below: that one reports
                # `internal_error`, which would tell the writer the server broke when in fact it
                # refused on purpose. A content-policy refusal happens before the transaction;
                # ownership/erasure refusals perform their cleanup inside _persist_turn.
                dropped = True
            except asyncio.CancelledError:
                # Cancelled mid-persist. Our one-shot cancel was consumed by the shield; the
                # worker keeps running (shielded), so await it out before giving up.
                consumer_gone = True
                try:
                    turn_index = await persist
                except (ConversationErasedError, ConversationOwnershipError, PersistencePolicyError):
                    # Dropped *and* abandoned. Caught only to keep a deliberate refusal out of the
                    # `logger.exception` below, which would report it as a persistence failure;
                    # policy errors carry no content and ownership errors are logged in _persist_turn.
                    # Deliberately does
                    # not set `dropped`: `consumer_gone` is True on this path, so there is nobody to
                    # tell on this stream — the next turn is told instead (below).
                    if delivery.reply_delivered:
                        await _remember_unsaved_turn(db, tenant_id, conversation_id, principal)
                except Exception:
                    logger.exception("turn persistence failed after cancellation (conversation=%s)", conversation_id)

            if dropped:
                delivery.stop_after_reply()
            # Superseded counts as moved on: the writer's next message is already waiting, so a
            # terminal error on this stream would reach nobody (the widget stopped reading it).
            moved_on = consumer_gone or delivery.detached or delivery.superseded
            if dropped and not moved_on:
                # After the adapter's RUN_FINISHED, on purpose: RUN_FINISHED means the reply
                # completed, not that the turn persisted, and this terminal error supersedes that
                # terminal status. Without it the browser shows a normal successful turn
                # that vanishes on the next reload — which reads as data loss whether or not the
                # refusal was correct.
                await emit(RunErrorEvent(message=TURN_NOT_SAVED_MESSAGE, code="turn_not_saved"))
            elif dropped and delivery.reply_delivered:
                # The writer already moved on: the conversation remembers, content-free, and its
                # next turn says so.
                await _remember_unsaved_turn(db, tenant_id, conversation_id, principal)

            # Post-commit hooks + epilogue, for a committed turn (turn_index is not None) that
            # wasn't cancelled or errored — a stop must not kick off fresh post-turn work,
            # and an errored turn gets no follow-up (its pre-response state, e.g.
            # the annotations extension's `before`-phase labels, already landed atomically inside
            # the persist transaction via `in_commit`). Only "active" turns reach this block, so
            # the `Epilogue.status` handed to producers is always "active" today.
            if turn_index is not None and not cancelled and error is None:
                after_commit_reached = True
                ctx.assistant_text = assistant_text_from_events(events_to_persist)

                # After-commit hooks + epilogue, under ONE wall-clock budget
                # so a slow hook or producer can never hold the stream open indefinitely.
                # Hooks run first — an extension that computes state for producers
                # (e.g. the annotations extension's inline classify) hands it over via `ctx.extras`
                # — then the producers. Everything is best-effort: whatever raises is logged and
                # skipped, on budget expiry the rest is dropped and the stream still closes; the
                # turn stays committed. NOTE: epilogue events are emitted live only — not in
                # `events_to_persist` (already committed), so they do not replay on history reload;
                # durable state must live elsewhere, e.g. `metadata.annotations`.
                if space.turn_hooks or self.epilogue:

                    async def _emit(wire_event: Any) -> None:
                        await emit(wire_event)

                    async def _emit_epilogue() -> None:
                        # The annotations extension's after-commit handoff: this turn's applied
                        # labels and the stored state before it (for producers that diff).
                        handoff = ctx.extras.get(ANNOTATIONS_EXTRA_KEY) or {}
                        epi = Epilogue(
                            tenant_id=ctx.tenant_id,
                            conversation_id=ctx.conversation_id,
                            turn_index=turn_index,
                            user_text=ctx.user_text,
                            assistant_text=ctx.assistant_text or "",
                            annotations=handoff.get("applied") or {},
                            previous_annotations=handoff.get("previous"),
                            # Always "active": the guard above already excluded cancelled/errored turns.
                            status="active",
                        )
                        if delivery.detached:
                            return  # producers only speak to the stream, and nobody reads it
                        for produce in self.epilogue:
                            try:
                                for wire_event in (await produce(epi)) or []:
                                    await _emit(wire_event)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                logger.exception("epilogue producer failed (conversation=%s)", conversation_id)

                    async def _post_commit() -> None:
                        for _ext_id, hooks in space.turn_hooks:
                            try:
                                await hooks.after_commit(ctx, turn_index, _emit)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                logger.exception("after-commit hook failed (conversation=%s)", conversation_id)
                        if self.epilogue:
                            await _emit_epilogue()

                    committed_index = turn_index
                    runtime_loop = asyncio.get_running_loop()

                    def _bill_committed_turn(rows: list[dict]) -> None:
                        # Appended to the committed turn in a short transaction of its own, outside
                        # the run's admission claim: a task a hook detached may record after the
                        # turn released it. The erasure guard is turn_in's: a conversation erased
                        # since the commit drops the rows, never re-keys them under its id. On the
                        # runtime's own loop the write is handed to a task (the store's write gate
                        # and a worker thread), so a busy write slot never stalls the loop; from any
                        # other thread or loop (a hook's `agent.run_sync` in `asyncio.to_thread`) it
                        # is written right there — a task there would belong to a loop `drain`
                        # never joins.
                        try:
                            on_runtime_loop = asyncio.get_running_loop() is runtime_loop
                        except RuntimeError:
                            on_runtime_loop = False
                        if on_runtime_loop:
                            self._bill_late(db, adapter.sdk, tenant_id, conversation_id, committed_index, rows)
                            return
                        try:
                            with (
                                db.claim_scope(None),
                                db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn,
                            ):
                                AgentRuntime._append_late_calls(
                                    txn, db, adapter.sdk, tenant_id, conversation_id, committed_index, rows
                                )
                        except ConversationErasedError:
                            _log_dropped_on_erasure(rows, conversation_id)

                    # Bound for the hooks and the epilogue, and left bound in any task they detach (an
                    # annotations classify still running when the budget expires bills this turn too).
                    commit_calls_token = bind_llm_call_sink(_bill_committed_turn)

                    try:
                        await asyncio.wait_for(_post_commit(), timeout=self.epilogue_budget_s)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "epilogue budget exceeded (%.1fs); dropped remaining follow-up (conversation=%s)",
                            self.epilogue_budget_s,
                            conversation_id,
                        )
                    except asyncio.CancelledError:
                        # Cancelled during the hooks/emit — the turn is already committed, so just
                        # stop (no card). Fall through to the finally.
                        consumer_gone = True
                    finally:
                        reset_llm_call_sink(commit_calls_token)
            if delivery.after_reply is not None:
                # Bounded by its own budget, and stopped by a detach or the conversation's next turn.
                await asyncio.wait({delivery.after_reply})
                if after_reply_calls and turn_index is not None:
                    self._bill_late(db, adapter.sdk, tenant_id, conversation_id, turn_index, after_reply_calls)
        except Exception:
            # Everything mid-stream is already handled above (the adapter loop's `except Exception`
            # runs the persist path); what lands here is pre-stream setup — conversation load,
            # memory fetch, dehydration — or the persist tail itself. Without this the stream
            # would end with zero events and the exception would surface only as asyncio's
            # GC-time "Task exception was never retrieved". Log it and close the stream with a
            # generic RUN_ERROR: no str(exc) to the client — setup failures quote DSNs and refs.
            logger.exception("turn failed outside the stream (conversation=%s)", conversation_id)
            # The commit tail failed: whatever the after-reply producers would still say is moot.
            delivery.stop_after_reply()
            if delivery.reply_delivered and turn_index is None and (consumer_gone or delivery.detached):
                # The commit failed after the writer had moved on: the next turn says so.
                await _remember_unsaved_turn(db, tenant_id, conversation_id, principal)
            if not (consumer_gone or delivery.detached):
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(
                        RunErrorEvent(message="internal error while running the turn", code="internal_error")
                    )
        finally:
            _settle(saving)  # whatever ended the turn, a replay no longer waits for it
            abandon()  # errored, refused at persist, failed, or cancelled before the stream
            self.active_turns.release(tenant_id, conversation_id)
            # Signal end-of-stream. When the consumer is gone nobody drains the queue, so an awaiting
            # put would block this task forever — drop the sentinel non-blockingly (the handle doesn't
            # need it, it already stopped). Otherwise the consumer is still draining, so await to
            # guarantee delivery even if a slow consumer left the (bounded) queue full.
            if consumer_gone or delivery.detached:
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(_STREAM_DONE)
            else:
                await queue.put(_STREAM_DONE)

    # --- conversations and blobs -----------------------------------------------------------------

    async def list_conversations(self, principal: Principal) -> dict:
        """The caller's conversations, latest first.

        Core lists what the caller **owns** (``owned: true``). Anything shared *with* them
        (``owned: false``, ``shared_by`` naming the owner, ``permission`` saying whether they may
        reply, ``unseen`` badging one they have not opened yet) is appended by whichever extension
        contributes sharing, through ``augment_conversation_list`` — so the section is simply
        absent on a server without one. The row shape is identical either way; owned rows come
        first, and neither half sorts the other's. A row pinned to a reserved sdk lists as ``read``.
        """
        return await _conversations.list_conversations(
            self.db, principal, hooks=await self._read_hooks(), read_only_sdks=self._reserved_sdks
        )

    def _begin_save(self, tenant_id: str, conversation_id: str) -> asyncio.Future:
        """A future a replay of this conversation waits on, settled once its turn is written."""
        saving = asyncio.get_running_loop().create_future()
        self._track_save(tenant_id, conversation_id, saving)
        return saving

    def _track_save(self, tenant_id: str, conversation_id: str, saving: asyncio.Future) -> None:
        """Remember a turn save in flight, so a replay of its conversation can wait for it."""
        key = (tenant_id, conversation_id)
        pending = self._persisting.setdefault(key, set())
        pending.add(saving)

        def _settled(done: asyncio.Future) -> None:
            pending.discard(done)
            if not pending and self._persisting.get(key) is pending:
                del self._persisting[key]

        saving.add_done_callback(_settled)

    async def read_conversation(self, principal: Principal, conversation_id: str) -> dict | None:
        """Turn-grouped replay: the stored AG-UI events, exactly as they went over the wire.

        Replaying each turn's ``events`` through the frontend's AG-UI mapper reconstructs the
        assistant side; ``user`` carries the turn's input (from the log-only user-message event).

        Readable by the owner, by anyone the owner shared it with, or by any member of the
        organization while a live org link exists; anyone else reads ``None``, same
        as a wrong id. ``permission`` tells a channel how much to enable — ``write`` means the
        caller may reply, ``read`` transcript only — and ``owned`` still gates the owner-only
        affordances (rename, delete, ratings). A conversation pinned to a reserved sdk reads as
        ``read`` for its owner too, since no turn may be posted there.

        A turn of this conversation still being saved is waited for (up to
        ``REPLAY_PERSIST_WAIT_S``): its reply has already reached the browser, and a replay read
        in between would show the conversation without it. Only a caller who may read the
        conversation waits — anyone else is answered at once, so the delay neither holds their
        request open nor tells them a save is in flight.
        """
        if not await self._await_pending_save(principal, conversation_id):
            return None
        return await _conversations.read_conversation(
            self.db,
            principal,
            conversation_id,
            access=self.access,
            hooks=await self._read_hooks(),
            read_only_sdks=self._reserved_sdks,
        )

    async def _await_pending_save(self, principal: Principal, conversation_id: str) -> bool:
        """Wait (up to ``REPLAY_PERSIST_WAIT_S``) for a turn of this conversation still being
        saved; ``False`` when the caller may not read it, who is answered at once instead."""
        if pending := self._persisting.get((principal.tenant_key, conversation_id)):
            # A snapshot taken now, while it is non-empty: the live set empties as saves settle,
            # and one may settle during the read check below.
            saving = set(pending)
            if not await _conversations.can_read(self.db, principal, conversation_id, access=self.access):
                return False
            await asyncio.wait(saving, timeout=REPLAY_PERSIST_WAIT_S)
        return True

    async def read_conversation_usage(self, principal: Principal, conversation_id: str) -> dict | None:
        """Every billed model call of a conversation, grouped by turn, for a usage panel. Its
        owner's only (a share recipient reads ``None``), with the same wait as
        :meth:`read_conversation` for a turn still being saved, so a read fired on
        ``RUN_FINISHED`` includes that turn."""
        if not await self._await_pending_save(principal, conversation_id):
            return None
        return await _conversations.read_conversation_usage(self.db, principal, conversation_id, access=self.access)

    async def conversation_activity(self, principal: Principal, conversation_id: str) -> dict | None:
        """When a conversation last changed (``updated_at``), for a channel to notice a turn written
        elsewhere without listing every conversation or replaying this one. Same reach as
        :meth:`read_conversation`; anyone it would refuse reads ``None``."""
        return await _conversations.conversation_activity(self.db, principal, conversation_id, access=self.access)

    async def rename_conversation(self, principal: Principal, conversation_id: str, title: str) -> dict | None:
        """Rename an owned conversation without changing its activity ordering.

        Strip and validate the title before accessing storage; raise ``InvalidConversationTitle``
        for an empty title or one over ``MAX_TITLE_LENGTH`` characters. Return the conversation
        id and normalized title, or ``None`` for a missing, erased or non-owned conversation.
        A share never grants administration; only anonymous principals may rename ownerless rows.
        """
        return await _conversations.rename_conversation(self.db, principal, conversation_id, title)

    async def conversation_dependents(self, principal: Principal, conversation_id: str) -> list | None:
        """The conversations extensions derived from an owned one (``Extension.dependents``), for
        the owner to decide whether erasing the source should take them along. ``None`` for a
        missing, erased or non-owned conversation; read-only. Raises ``ErasureRefused``
        when the erase would refuse this set (a dependent of another owner, too many)."""
        return await _conversations.conversation_dependents(
            self.db, principal, conversation_id, extensions=self.extensions
        )

    async def erase_conversation(
        self,
        principal: Principal,
        conversation_id: str,
        *,
        dependents_fingerprint: str | None = None,
    ) -> bool:
        """Erase an owned conversation, leaving a gravestone that refuses late persistence.

        Return ``False`` for a missing, erased or non-owned conversation. Run every installed
        extension's ``on_erase``, regardless of agent roster, inside the same transaction as
        erasing both histories, unreferenced blobs, and pending replication envelopes. A hook
        failure aborts the transaction and propagates to the caller.

        ``dependents_fingerprint`` — the one ``conversation_dependents`` handed out with what the
        owner was shown — is the owner's opt-in to erase, in the same transaction, the
        conversations extensions derived from this one (``Extension.dependents``). The
        server resolves them itself, so a caller never names them, and refuses unless it resolves
        that very set: nothing the owner was not shown is ever taken along. A dependent of another
        owner, too many, or a changed set raises ``ErasureRefused`` and nothing is erased. Left
        out, dependents stay.

        The constructor's ``erase_usage`` policy decides whether to preserve anonymous billing
        (``"tombstone"``, the default) or remove it (``"delete"``). A share grants no administration,
        and only anonymous principals may erase ownerless rows. Tenant scope always comes from
        the principal.
        """
        return await _conversations.erase_conversation(
            self.db,
            principal,
            conversation_id,
            usage=self._erase_usage,
            extensions=self.extensions,
            dependents_fingerprint=dependents_fingerprint,
        )

    async def read_blob(self, principal: Principal, blob_id: str) -> tuple[bytes, str] | None:
        """An artifact's bytes and media type. Readable by the conversation's owner OR anyone it is
        shared with — by grant or by a live org link; a ref belonging to another
        tenant, or to a conversation the caller can neither own nor read via a share, is ``None``.

        ``blob_id`` is the bare sha256 hexdigest ``ragbits.artifact`` events and user-message
        attachment refs carry (``blobs.make_ref``); the bytes live in the blob store, never in the
        event log (*Blob* in ``core/CONTEXT.md``)."""
        return await _conversations.read_blob(self.db, principal, blob_id, access=self.access)


# --- persistence ---------------------------------------------------------------------------------


def _log_dropped_on_erasure(rows: list[dict], conversation_id: str) -> None:
    logger.info(
        "dropped %d model call(s) recorded after the conversation was erased (conversation=%s)",
        len(rows),
        conversation_id,
    )


async def _remember_unsaved_turn(db: Database, tenant_id: str, conversation_id: str, writer: Principal | None) -> None:
    """Remember that ``writer``'s last turn here was not saved, or forget it with ``None``.

    Best-effort: the marker only decides whether a notice is shown, so a failed write is logged and
    never turns into a failure of the turn that made it."""
    marker = {"at": now_utc().isoformat(), "user_id": writer.user_id} if writer is not None else None
    try:
        await asyncio.to_thread(AguiStore(db).mark_unsaved_turn, tenant_id, conversation_id, marker)
    except Exception:
        logger.exception("could not record the unsaved-turn marker (conversation=%s)", conversation_id)


async def _turn_parent(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    row: dict | None,
    requested: object,
    user_id: str | None,
) -> str | None:
    """The turn's ``parent_conversation_id``.

    A conversation that exists keeps the parent it was created with, read as ``None`` once that
    parent is erased — one extra read, and only for a conversation that names one. A new one takes
    the parent its client named when :func:`accepted_parent` does, judged against ``user_id``, the
    writer who will own it; the insert judges again inside its own transaction, so a parent erased
    in between is never stored."""
    if row is not None:
        parent = row.get("parent_conversation_id")
        if parent is None:
            return None
        return parent if await AguiStore(db).aget_conversation(tenant_id, parent) is not None else None
    if requested is None:
        return None
    return await db.aread(lambda view: accepted_parent(view, tenant_id, conversation_id, requested, user_id))


def _register_conversation(db: Database, sdk: str, ctx: TurnContext, title_hint: str | None) -> bool:
    """Land the conversation's registry row (and its first-turn title) before the agent runs.

    Everything else about a turn is still written by ``_persist_turn`` once the stream ends. This
    only creates the row a client needs in order to act on the reply it is already looking at: the
    feedback write is gated on the conversation row existing, so a thumb pressed the instant a
    first reply finishes used to 404 against a conversation that provably existed on the user's
    screen (the feedback-capture persist race). The row now exists from the first token.

    Deliberately narrow. Three things it must NOT do, each a way to break something that works:

    - **No journal write.** ``_persist_journal_memory`` writes a full-state checkpoint instead of
      the adapter's delta whenever the journal head moved since the turn loaded its memory. A
      turn-start append would move the head every time, silently degrading every turn to a
      checkpoint and undoing the per-turn deltas the journal exists for. Nothing here
      touches ``memory_journal``.
    - **No ``agui_events`` or ``turns`` row.** ``next_turn_index`` allocates from the MAX over both
      tables under the persist lock; a row written here would consume index N and leave the rest of
      the exchange at N+1, rendering one turn as two. The event log stays buffered to the end.
    - **No long-held transaction.** Entered and left immediately rather than kept open across the
      run: redb has ONE writer, so a write transaction held for the whole agent run would stall
      every other conversation's persistence process-wide, and an erase landing mid-run could not
      land at all.

    Uses ``store.turn()`` rather than a bare ``ensure_conversation`` so the row is created under
    the same erased/ownership guards the persist path takes — one set of invariants, not two.
    Returns False when those guards refuse: an erased gravestone (which ``get_conversation``
    reports as nonexistent, hence the caller's ``row is None``), or a conversation another user
    created since the turn-start owner check. Neither is fatal here — the turn runs on and
    ``_persist_turn`` raises the same error under the same guard, dropping it exactly as it does
    today. Registration closes a race; it is not a new gate.
    """
    store = AguiStore(db, sdk=sdk)
    # Same derivation as ``_persist_turn`` — the owner this turn was authorized against, not the
    # writer. A write-shared conversation is legitimately continued by someone who
    # does not own it; passing the writer would make store.turn() refuse the registration as an
    # ownership violation and lose the row this function exists to create.
    owner_user_id = ctx.owner_user_id or (ctx.principal.user_id if ctx.principal else None)
    try:
        with store.turn(
            ctx.tenant_id,
            ctx.conversation_id,
            owner_user_id=owner_user_id,
            channel=ctx.channel_id,
            parent_conversation_id=ctx.parent_conversation_id,
        ):
            # turn() itself does the create-if-missing and the guarded erased/ownership checks;
            # the title is the only extra write, so a run killed mid-stream leaves a conversation
            # the user can recognise in the sidebar instead of an untitled empty one. Idempotent
            # (only when no title is set), which keeps _persist_turn's own call a no-op afterwards.
            if title_hint:
                store.set_title_if_empty(ctx.tenant_id, ctx.conversation_id, title_hint[:MAX_TITLE_LENGTH])
    except (ConversationErasedError, ConversationOwnershipError) as exc:
        logger.info("skipping turn-start conversation registration (conversation=%s): %s", ctx.conversation_id, exc)
        return False
    return True


def _persist_turn(
    db: Database,
    sdk: str,
    run_id: str | None,
    ctx: TurnContext,
    wire_events: list[dict],
    usage: dict,
    title_hint: str | None,
    status: str,
    memory_cipher: PayloadCipher | None = None,
    turn_hooks: Sequence[tuple[str, TurnHooks]] = (),
    access: AccessPolicy | None = None,
) -> int:
    """ONE write transaction per turn (events + usage + llm_calls + blob links + memory + session
    id + the conversation's status + extension in-commit hooks), like the runners.

    Returns the committed ``turn_index`` so the caller can run the post-commit hooks and epilogue
    against it. A dropped turn **raises** rather than returning a sentinel: the writer
    has to be told their turn was not saved, and the caller cannot act on that through a value.

    A conversation erased while this run was streaming (the delete landed between load and
    persist), or created and owned by *another user* since the turn-start ownership check,
    raises from ``store.turn()`` — the gravestone must not be resurrected, and the turn must not
    append into someone else's conversation. Either way the turn's persistence is dropped (for an
    erase, losing the in-flight turn is the intended outcome), including any Claude session rows
    the SDK mirrored mid-run in its own small transactions; the compensating cleanup runs and then
    the error is re-raised, so no annotation is scheduled and the caller can name the outcome on
    the wire. Journal-mode memory writes need no such cleanup: they happen inside this
    transaction, so the abort drops them with everything else."""
    store = AguiStore(db, sdk=sdk)
    # The owner this turn was authorized against — the conversation's existing owner when continuing
    # one, the writer themselves when this turn creates it. Not simply the writer: a write-shared
    # conversation is legitimately continued by someone who does not own it, and
    # passing the writer here would make store.turn() drop every such turn as an ownership violation.
    owner_user_id = ctx.owner_user_id or (ctx.principal.user_id if ctx.principal else None)
    # Who to bill this turn to: the *writer*, which for a write-shared conversation
    # is not the owner above. Written on every served turn, not only when the two differ — the erase
    # tombstone rewrites `conversation_id`, so a NULL here could never afterwards be resolved back to
    # an owner, and "cost by actor" would grow a join it cannot satisfy.
    actor_user_id = ctx.principal.user_id if ctx.principal else None
    # Read once: both the commit path and the dropped-turn cleanup below branch on it, and it must
    # be the same answer in both (the adapter is long done by now, so it cannot change under us).
    turn_outcome = memory_outcome_of(ctx)
    # Redact before the transaction, not inside it: store.turn() takes redb's process-wide
    # exclusive writer, and the credential scan over a large turn must not hold it.
    wire_events = redacted_events(wire_events, ctx.conversation_id)
    try:
        with store.turn(
            ctx.tenant_id,
            ctx.conversation_id,
            owner_user_id=owner_user_id,
            channel=ctx.channel_id,
            parent_conversation_id=ctx.parent_conversation_id,
        ) as txn:
            if ctx.owner_user_id is not None and ctx.principal is not None:
                # A write grantee's run was authorized at turn start, minutes ago. Re-check
                # inside the persist transaction: an owner who revokes mid-stream expects that to
                # take effect, and without this the turn still lands — leaving a message in their
                # transcript that the writer can no longer even see. Only on the grantee branch,
                # so an owner's own turn (which nobody can revoke) still costs nothing.
                # `access` is the runtime's own policy object, threaded in rather than resolved
                # here: this must be the SAME policy `run_turn` authorized against, or a mid-run
                # revocation would be judged by a different rule than the one that admitted the
                # turn. Called inside the open core-scoped WriteView, so it may take read views
                # only — which is exactly what the sharing implementation does.
                policy = access if access is not None else OwnerOnlyAccess()
                still_allowed = policy.permission(db, ctx.principal, ctx.conversation_id, is_owner=False)
                if not still_allowed.can_write:
                    raise ConversationOwnershipError(
                        f"write access to conversation {ctx.conversation_id!r} was revoked during the run "
                        "— refusing to persist into it"
                    )
            turn_index = store.next_turn_index(ctx.tenant_id, ctx.conversation_id)
            store.append_events(ctx.tenant_id, ctx.conversation_id, turn_index, run_id, wire_events, pre_redacted=True)
            store.append_usage(
                ctx.tenant_id,
                ctx.conversation_id,
                turn_index,
                ctx.provider,
                ctx.model,
                usage,
                actor_user_id=actor_user_id,
                channel=ctx.channel_id,
            )
            if ctx.blob_refs:
                store.link_blobs(ctx.tenant_id, ctx.conversation_id, ctx.blob_refs)
            if ctx.llm_calls:
                store.append_llm_calls(ctx.tenant_id, ctx.conversation_id, turn_index, ctx.llm_calls)
            # _persist_journal_memory is the one place that reads the journalled variants apart;
            # it no-ops for the two that store nothing, so there is no guard to repeat here.
            _persist_journal_memory(db, ctx, memory_cipher, txn)
            if isinstance(turn_outcome, SelfManaged) and turn_outcome.session_id:
                store.set_provider_session_id(ctx.tenant_id, ctx.conversation_id, turn_outcome.session_id)
            if title_hint:
                store.set_title_if_empty(ctx.tenant_id, ctx.conversation_id, title_hint[:MAX_TITLE_LENGTH])
            # How the run ended, in the same transaction as the run itself. Written before the
            # extension hooks so a hook reads the status the turn is about to commit, and inside
            # the transaction because a turn's outcome is part of the turn: a separate write would
            # cost a third fsync on the process-wide writer, and a crash in the gap between the two
            # commits would leave a finished conversation reading `active` forever. A dropped turn
            # (erased/ownership) aborts this along with everything else, which is what we want —
            # there is no outcome to record for an exchange that was never recorded.
            store.set_status(ctx.tenant_id, ctx.conversation_id, status)
            if ctx.pending_resumes is not None and actor_user_id is not None:
                store.set_pending_resumes(
                    ctx.tenant_id, ctx.conversation_id, actor_user_id, ctx.pending_resumes if status == "active" else {}
                )
            ctx.tool_names = tool_names_from_events(wire_events)
            # Extension in-commit hooks: same atomicity as the turn (e.g. the annotations
            # extension lands the `before`-phase labels with the turn they describe). The view is
            # re-scoped per hook, so each extension writes only its own tables. A hook that
            # raises aborts the whole turn's persistence — the documented contract: only raise to
            # refuse the turn.
            for ext_id, hooks in turn_hooks:
                hook_started = time.monotonic()
                hooks.in_commit(ctx, txn.scoped(ext_id), turn_index)
                held = time.monotonic() - hook_started
                if held > IN_COMMIT_BUDGET_S:
                    # The writer is exclusive and process-wide, so this hook delayed every other
                    # conversation's persistence by `held`. Name it: the symptom (turns stalling
                    # everywhere) surfaces nowhere near the extension that caused it.
                    logger.warning(
                        "extension %r held the turn transaction for %.2fs in in_commit "
                        "(conversation=%s, budget=%.2fs) — every other write in the process waited "
                        "on it; move the slow part to before_turn or after_commit",
                        ext_id,
                        held,
                        ctx.conversation_id,
                        IN_COMMIT_BUDGET_S,
                    )
    except (ConversationErasedError, ConversationOwnershipError) as exc:
        # `cause` is the only place the erase/revoke distinction survives: the wire code is
        # deliberately neutral (the grantee reads it, and the owner's choice of action is
        # not theirs to see), so without this an erase spike and a revoke spike would be one number.
        logger.info(
            "dropping the turn's persistence (conversation=%s, cause=%s): %s",
            ctx.conversation_id,
            type(exc).__name__,
            exc,
        )
        # Compensating cleanup in a second short write transaction: session rows and blobs were
        # committed mid-run in their own transactions, *before* the (now aborted) persist that
        # would have justified them.
        with db.write_sync(CORE.module_id) as cleanup:
            rotated = turn_outcome.session_id if isinstance(turn_outcome, SelfManaged) else None
            session_ids = {session_id for session_id in (ctx.session_id, rotated) if session_id is not None}
            if session_ids:
                delete_sessions(cleanup, ctx.tenant_id, session_ids)
            # Blobs dehydrated during this turn would be orphaned forever (their conversation
            # links never landed, and the dropped turn's events never recorded a mention). GC
            # each unless the blob_refs reverse index shows any conversation still referencing
            # it — a byte-identical blob owned by another conversation (content-addressed dedup)
            # survives. Agent memory lives in memory_journal, not in a blob, so there is no
            # memory-blob owner to guard against here.
            for ref in ctx.blob_refs:
                if not cleanup.prefix(BLOB_REFS, ctx.tenant_id, ref, limit=1):
                    cleanup.delete(BLOBS, (ctx.tenant_id, ref))
        # Re-raised, not swallowed into a `None`: the writer has to be told the turn was not saved,
        # and the caller cannot tell "dropped" from "committed" through a sentinel that
        # a successful turn could never return anyway. Raised *after* the cleanup commits, so the
        # compensating write is not skipped by the unwind.
        raise
    return turn_index


def _persist_journal_memory(db: Database, ctx: TurnContext, cipher: PayloadCipher | None, txn) -> None:
    """One turn's memory into the journal, inside the caller's turn transaction.

    The policy itself — which outcomes journal nothing, when a delta may append and when the full
    state must be checkpointed — is :func:`~rb2.core.persistence.journal_turn_memory`, shared
    with the host's commit pipeline so the two writers cannot drift apart on it.
    This is the runtime's binding of that policy to a :class:`~rb2.core.adapter.TurnContext`:
    the loaded state and the journal head the turn loaded at.
    """
    journal_turn_memory(
        MemoryJournalStore(db, cipher),
        ctx.tenant_id,
        ctx.conversation_id,
        memory_outcome_of(ctx),
        base_seq=ctx.journal_base_seq,
        prior=bytes(ctx.memory) if ctx.memory else None,
        txn=txn,
    )
