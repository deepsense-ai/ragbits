"""The adapter seam that makes the serving layer SDK-agnostic.

An adapter turns one AG-UI run request into a stream of AG-UI events, reading and writing the
agent-native memory through the ``TurnContext``. The app owns persistence; the adapter only fills in
the context's output fields while (or right after) streaming. Whatever the SDK, the app-side contract
is identical:

    events_out = adapter.stream(ctx)   # async iterator of ag_ui BaseEvents, RUN_STARTED..RUN_FINISHED
    ctx.memory_outcome / ctx.usage / ctx.llm_calls                    # filled once the stream ends

Memory is deliberately opaque here: a JOURNALLED adapter reads ``ctx.memory`` and answers with a
``MemoryOutcome`` the app journals; a SELF_MANAGED one (the Claude Agent SDK) ignores that payload
and resumes through ``session_id`` + ``session_store``, its own mechanism, mirrored to the embedded
database. Which of the two an adapter is, it declares as its :class:`MemoryPolicy`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ag_ui.core import BaseEvent, RunAgentInput

from .principal import Principal, Speaker

if TYPE_CHECKING:
    from .capability import Capability


@dataclass
class TurnContext:
    """Everything one agent turn needs (inputs) and produces besides events (outputs)."""

    tenant_id: str
    conversation_id: str
    run_input: RunAgentInput

    # inputs — the conversation's stored agent memory, loaded by the app before the run
    memory: bytes | None = None
    session_id: str | None = None
    session_store: Any | None = None
    principal: Principal | None = None
    # Which channel admitted this turn (the extension id of the channel — ``"web"`` for the chat
    # frontend). Stamped by the runtime and persisted with the turn: once two
    # channels can mint principals for one tenant, which surface a turn came through is not
    # derivable from anything else. ``None`` only on rows recorded before the field existed.
    channel_id: str | None = None
    # Which agent serves this turn — the registered name (``app.agent(name=...)``, the adapters
    # key). The runtime resolves the agent's extension roster by it: which hooks
    # run and in what order, which capabilities merge. ``None`` only on a context built by hand.
    agent_name: str | None = None
    # Who owns the conversation this turn was authorized against — set only when that is someone
    # other than ``principal`` (a write-shared conversation). The persist re-checks it
    # under the row lock, so a thread id that gets created and owned by a *different* user mid-run is
    # still refused; without it, every write grantee's turn would read as that violation.
    owner_user_id: str | None = None
    # Who spoke this turn when that is not ``principal`` — the person behind a location's message.
    # Recorded and handed to the agent; never consulted for access.
    speaker: Speaker | None = None
    # The conversation this turn's conversation was started from — its parent, or
    # ``None``. On the turn that creates the conversation it is the parent the client named in
    # ``forwardedProps.parent_conversation_id``, once core accepted it (a live conversation of the
    # same tenant and owner); on every later turn the one stored with the conversation, while that
    # parent is still live. Read-only for extensions: core sets it before any hook runs.
    parent_conversation_id: str | None = None
    # the tenant's blob store — where an adapter persists artifact bytes a tool produced this turn
    # (see ``rb2.core.artifacts.drain_artifacts``); the app wires it before streaming.
    blob_store: Any | None = None
    # the journal head at load time — the persist re-checks it under the turn lock and falls back
    # to a checkpoint when it moved (a concurrent turn landed first).
    journal_base_seq: int | None = None
    # the turn's user message text, set by the app before any hook runs (None on a resume turn,
    # which carries no new user input) — so extensions read it off the context instead of each
    # re-deriving it from run_input.
    user_text: str | None = None
    # the tools this turn called, by name and in call order — set by the runtime from the turn's
    # events just before the in-commit hooks, so an extension can react to what the agent did
    # without reading another extension's tables.
    tool_names: tuple[str, ...] = ()
    # what the model gets this turn — every extension's tool specs and context blocks, resolved
    # by the runtime after the before-turn hooks and merged in the agent's extension order.
    # The ONE field an adapter reads capabilities from: never ``extras``, never a catalog argument.
    # Declared after ``__init__`` so the dataclass needs no runtime import of the capability module.
    capabilities: Capability = field(default_factory=lambda: _empty_capability())

    # For adapters with reusable SDK confirmation ids, the runtime issues fresh wire ids
    # per interrupt. None leaves SDK-managed resume protocols alone.
    pending_resumes: dict[str, str] | None = None

    # outputs — filled by the adapter during/after streaming, persisted by the app
    #: What this turn did with its agent memory — see :data:`MemoryOutcome`. One discriminated
    #: value: which variant it is decides how (and whether) the turn is journalled. Left ``None``
    #: by an adapter with nothing to say, which :func:`memory_outcome_of` reads as ``NOTHING_RAN``.
    #: Set it after the turn's last event: a stop in between keeps this memory but not the events
    #: still unsent, so memory would run ahead of the log.
    memory_outcome: MemoryOutcome | None = None
    usage: dict = field(default_factory=dict)
    llm_calls: list[dict] = field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    # blob:// refs the server stored for this turn (upload dehydration, emitted artifacts) —
    # persisted as conversation_blobs links, which is what authorizes GET /blobs downloads.
    blob_refs: list[str] = field(default_factory=list)
    # the reply's plain text, set by the app once the stream ends (before post-commit hooks run)
    # — the input to after-the-fact consumers like classification.
    assistant_text: str | None = None
    # per-turn scratch for serve extensions, keyed by extension id (see rb2.core.hooks.TurnHooks):
    # private to one extension's own hooks and capability provider — core reads nothing here
    # except the two documented keys it names itself so the halves cannot drift:
    # ``registration.SETTINGS_EXTRA_KEY`` and ``epilogue.ANNOTATIONS_EXTRA_KEY``.
    extras: dict[str, Any] = field(default_factory=dict)


def _empty_capability() -> Capability:
    from .capability import Capability

    return Capability()


class ContextWindowExceededError(RuntimeError):
    """The conversation no longer fits the model's context window and this turn could not be
    rescued by automatic compaction (it already streamed content, compaction was disabled, or
    compaction itself failed). The serve app maps this to a RUN_ERROR with ``code="context_limit"``
    and the exception text verbatim — so raise it with a message written for the end user, not the
    operator. An adapter that compacted memory before raising should still set ``ctx.memory_outcome``
    to the shortened state: the app persists memory even for error turns, so the user's next message
    runs against it."""


class RunFailure(RuntimeError):
    """A turn failure the application words itself, with its own error code.

    The serve app maps it to a RUN_ERROR with the exception text verbatim and ``code`` (an adapter
    that reports errors itself, such as the Pydantic AI one, carries the code too), so a host's
    chat can tell its application's own messages apart by code and render them as it chooses.
    Raise it with a message written for the end user. The code is namespaced (``myapp.budget``),
    so it can never be one of core's own codes, which the widget gives meaning to."""

    def __init__(self, message: str, *, code: str) -> None:
        namespace, _, name = code.partition(".")
        if not namespace or not name:
            raise ValueError(f"A RunFailure code is namespaced as '<application>.<name>', not {code!r}")
        super().__init__(message)
        self.code = code


class MemoryPolicy(Enum):
    """Who persists a conversation's agent memory — the adapter's answer, declared up front.

    Read *before* the run, because it decides what the app has to do to prepare the turn: whether to
    materialize the memory journal into ``TurnContext.memory``, and whether to hand the adapter a
    session store. It is a property of the SDK, not of a turn, so it never varies per conversation.
    """

    #: The app owns persistence: it materializes ``memory_journal`` into ``TurnContext.memory``
    #: before the run and journals whatever ``MemoryOutcome`` the adapter answers with.
    #: Pydantic AI, the OpenAI Agents SDK, and both ragbits levels — every snapshot-shaped SDK.
    JOURNALLED = "journalled"
    #: The SDK owns persistence: it writes its own transcript through the session store the app
    #: injects (``TurnContext.session_store``) and resumes from ``session_id``, so there is no
    #: journal to materialize and no journalled outcome to write back. The Claude Agent SDK.
    SELF_MANAGED = "self_managed"


class NoMemoryReason(Enum):
    """Why a turn stored no agent memory. The distinction is the point: all three used to look
    identical to the app (every output field left at ``None``), so a lost turn was indistinguishable
    from a legitimate one and committed as a clean success."""

    #: No run produced a history — a class adapter whose run yielded none, or any adapter that
    #: answered with no outcome at all (what :func:`memory_outcome_of` reads a missing one as).
    #: Nothing was lost; there was nothing to store.
    #:
    #: Note what this reason canNOT cover: an agent *function* that legitimately runs no agent
    #: (a canned reply, an artifact-only producer) is indistinguishable from one that ran an agent
    #: and lost its handle — the yielded handle is the only signal either way — so the ragbits and
    #: OpenAI function adapters report ``NOT_HARVESTED`` for both. Telling them apart would need a
    #: second signal from the function, which the contract does not have.
    NOTHING_RAN = "nothing_ran"
    #: A run produced memory and the adapter deliberately dropped it. The confirmation-interrupt
    #: path: storing v1's "awaiting confirmation" tool result would tell the resume run the tool had
    #: already answered. Usage is still real and still billed.
    WITHHELD = "withheld"
    #: A run produced memory and it was **lost** — the agent function never yielded its result
    #: handle, so there was nothing to harvest. The reply reached the user; the conversation will
    #: not remember it. This is a contract violation, not an outcome.
    NOT_HARVESTED = "not_harvested"


@dataclass(frozen=True)
class MemoryStamp:
    """Which wire format produced a turn's memory payloads — frozen onto every journal row.

    ``version`` is optional because its source is ``runners._common.sdk_version()``, which answers
    ``None`` when the distribution it names is not installed. The journal stores that as NULL: the
    format family is still known, the version that wrote it simply is not.
    """

    sdk: str
    version: str | None


@dataclass(frozen=True)
class AppCut:
    """The adapter hands back the whole state; the app cuts the turn's delta against what it loaded.

    The ``app.agent`` function shape: consumer code may edit the history it was handed, so the
    adapter cannot know what the delta is.
    """

    full: bytes
    stamp: MemoryStamp


@dataclass(frozen=True)
class AdapterCut:
    """The adapter already cut this turn's delta. ``full`` is still required: if the journal head
    moved while the run was streaming, the app falls back to writing the whole state instead."""

    full: bytes
    entries: tuple[bytes, ...]
    stamp: MemoryStamp


@dataclass(frozen=True)
class Rewritten:
    """History no longer prefixes the stored journal — compaction, or a prompt rewrite — so the
    whole state is written as a checkpoint and reads restart from it.

    Carries no separate checkpoint payload: the checkpoint has always been byte-identical to the
    full state at every producing site, and two fields that must agree are a bug waiting to happen
    (the old shape needed a defensive ``or b""`` to guard exactly that coupling).
    """

    full: bytes
    stamp: MemoryStamp


@dataclass(frozen=True)
class SelfManaged:
    """The SDK persisted its own memory; the app records only the session to resume from."""

    session_id: str | None = None


@dataclass(frozen=True)
class NoMemory:
    """This turn stored no memory, and why."""

    reason: NoMemoryReason


#: What a turn did with its agent memory. One discriminated value replaces five independent optional
#: fields whose valid combinations were a runtime convention ("mutually exclusive; checkpoint wins")
#: rather than a type.
MemoryOutcome = AppCut | AdapterCut | Rewritten | SelfManaged | NoMemory


@runtime_checkable
class AgentAdapter(Protocol):
    """One per agent. ``sdk`` is its stable serving name on conversations and usage rows.

    Declare ``framework`` to identify the native memory format, matching
    ``MemoryStamp.sdk``. Multiple serving names can share this format. Both this
    attribute and the memory policy are optional for structural adapters.

    An adapter may also declare ``memory_policy: MemoryPolicy`` to say who persists its agent
    memory; omitting it means :data:`MemoryPolicy.JOURNALLED`. The runtime reads this optional attribute
    separately. A required data member would make ``isinstance(x, AgentAdapter)`` false for
    every adapter that correctly omits it. Read it through :func:`memory_policy_of`, never directly.

    Likewise optional, ``attachment_kinds`` names the AG-UI part types (``"image"``, ``"audio"``,
    ``"video"``, ``"document"``) the adapter can hand its SDK. The runtime refuses a new message
    carrying any other kind before it stores a byte. Omitting it, or ``None``, accepts every kind,
    as before. An empty collection accepts no attachments. Read it through
    :func:`attachment_kinds_of`.
    """

    sdk: str

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]: ...


def memory_outcome_of(ctx: TurnContext) -> MemoryOutcome:
    """This turn's :data:`MemoryOutcome`, canonicalized.

    An adapter that never set one had nothing to store, which is :data:`NoMemoryReason.NOTHING_RAN`
    — a real outcome, not an absence. Reading through here rather than off the attribute is what
    keeps "nothing ran" from being confused with "memory was lost" (:data:`NoMemoryReason`).
    """
    return ctx.memory_outcome if ctx.memory_outcome is not None else NoMemory(reason=NoMemoryReason.NOTHING_RAN)


def memory_policy_of(adapter: object) -> MemoryPolicy:
    """The adapter's declared :class:`MemoryPolicy`, defaulting to ``JOURNALLED``.

    Defaulting rather than requiring the attribute is deliberate: ``AgentAdapter`` is a structural
    Protocol, so a bring-your-own adapter (and every stub in the test suite) conforms without
    inheriting anything and cannot be given a class-level default by the Protocol itself.
    ``JOURNALLED`` is the safe default — it is the behaviour those adapters already get.
    """
    policy = getattr(adapter, "memory_policy", None)
    return policy if isinstance(policy, MemoryPolicy) else MemoryPolicy.JOURNALLED


#: The attachment kinds an adapter or agent runner can declare: AG-UI's multimodal user-content
#: part types. ``binary`` is absent because the request gate refuses it whatever the adapter says.
ATTACHMENT_KINDS: frozenset[str] = frozenset({"image", "audio", "video", "document"})


def normalize_attachment_kinds(kinds: object, *, owner: str) -> frozenset[str] | None:
    """A declared ``attachment_kinds`` as a frozenset, ``None`` when nothing is declared.

    A collection of names is required even for one kind. A bare string would otherwise read as
    its letters. ``TypeError`` for the wrong shape and ``ValueError`` for an unknown kind both
    name ``owner``.
    """
    if kinds is None:
        return None
    if isinstance(kinds, (str, bytes)) or not isinstance(kinds, Collection):
        raise TypeError(f"{owner}: attachment_kinds must be a collection of kinds, got {type(kinds).__name__}")
    for kind in kinds:
        if not isinstance(kind, str):
            raise TypeError(f"{owner}: attachment_kinds entries must be strings, got {type(kind).__name__}")
    declared = frozenset(kinds)
    unknown = declared - ATTACHMENT_KINDS
    if unknown:
        raise ValueError(
            f"{owner}: unknown attachment kind(s) {', '.join(sorted(unknown))}; "
            f"use {', '.join(sorted(ATTACHMENT_KINDS))}"
        )
    return declared


def attachment_kinds_of(adapter: object) -> frozenset[str] | None:
    """The adapter's declared attachment kinds, or ``None`` when it accepts any kind.

    Optional for the same reason as :func:`memory_policy_of`: a structural adapter conforms without
    inheriting anything, and an adapter written before the attribute existed keeps the behaviour it
    always had. Validated here, so a malformed declaration fails at registration
    (``validate_adapter_names``) rather than on the first upload.
    """
    owner = f"adapter {getattr(adapter, 'sdk', type(adapter).__name__)!r}"
    return normalize_attachment_kinds(getattr(adapter, "attachment_kinds", None), owner=owner)
