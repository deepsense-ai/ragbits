"""The adapter seam that makes the serving layer SDK-agnostic.

An adapter turns one AG-UI run request into a stream of AG-UI events, reading and writing the
agent-native memory through the ``TurnContext``. The app owns persistence; the adapter only fills in
the context's output fields while (or right after) streaming. Whatever the SDK, the app-side contract
is identical:

    events_out = adapter.stream(ctx)   # async iterator of ag_ui BaseEvents, RUN_STARTED..RUN_FINISHED
    ctx.new_memory / ctx.new_session_id / ctx.usage / ctx.llm_calls   # filled once the stream ends

Memory is deliberately opaque here: Pydantic AI round-trips a serialized ModelMessages payload via
``memory``/``new_memory`` (persisted per turn in the memory journal); the Claude Agent SDK ignores
that payload and uses ``session_id`` + ``session_store`` (its native resume mechanism, mirrored to Postgres).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ag_ui.core import BaseEvent, RunAgentInput

from .principal import Principal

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
    # frontend). Stamped by the runtime and persisted with the turn (@nb/adr/0039): once two
    # channels can mint principals for one tenant, which surface a turn came through is not
    # derivable from anything else. ``None`` only on rows recorded before the field existed.
    channel_id: str | None = None
    # Which agent serves this turn — the registered name (``init_agent(name=...)``, the adapters
    # key). The runtime resolves the agent's extension roster by it (@nb/adr/0043): which hooks
    # run and in what order, which capabilities merge. ``None`` only on a context built by hand.
    agent_name: str | None = None
    # Who owns the conversation this turn was authorized against — set only when that is someone
    # other than ``principal`` (a write-shared conversation, @nb/adr/0022). The persist re-checks it
    # under the row lock, so a thread id that gets created and owned by a *different* user mid-run is
    # still refused; without it, every write grantee's turn would read as that violation.
    owner_user_id: str | None = None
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
    # what the model gets this turn — every extension's tool specs and context blocks, resolved
    # by the runtime after the before-turn hooks and merged in the agent's extension order
    # (@nb/adr/0042, @nb/adr/0043).
    # The ONE field an adapter reads capabilities from: never ``extras``, never a catalog argument.
    # Declared after ``__init__`` so the dataclass needs no runtime import of the capability module.
    capabilities: Capability = field(default_factory=lambda: _empty_capability())

    # outputs — filled by the adapter during/after streaming, persisted by the app
    # new_memory is the turn's FULL final state: the head-race checkpoint source, and — when an
    # adapter sets neither entries nor checkpoint (the init_agent function shape) — the input to
    # the serve layer's own prefix-cut.
    new_memory: bytes | None = None
    # the turn's delta (each element one JSON array chunk) / a full-state checkpoint (compaction,
    # prefix divergence). Mutually exclusive; checkpoint wins when both are set.
    new_memory_entries: list[bytes] | None = None
    new_memory_checkpoint: bytes | None = None
    # which wire format (family + dist version) produced this turn's memory payloads — stamped
    # onto the journal rows (entries freeze the format they were written in). The family is
    # stamped per row because conversations.sdk holds the registration NAME for init_agent
    # functions, not the format family.
    memory_sdk: str | None = None
    memory_sdk_version: str | None = None
    new_session_id: str | None = None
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
    operator. An adapter that compacted memory before raising should leave the compacted bytes in
    ``ctx.new_memory``: the app persists memory even for error turns, so the user's next message
    runs against the shortened history."""


@runtime_checkable
class AgentAdapter(Protocol):
    """One per SDK. ``sdk`` tags the conversation and its usage rows."""

    sdk: str

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]: ...
