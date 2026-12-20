"""The extension seam: how an installed feature plugs into the core server.

A feature ships as its own distribution and declares one entry point in the ``rb2.extensions``
group::

    [project.entry-points."rb2.extensions"]
    feedback = "rb2.feedback:extension"

The value is a **zero-argument factory** returning an :class:`Extension` (or an
:class:`ExtensionSource` that produces one). An extension is an id and its parts, grouped by who
consumes them — the three spaces as types:

- :class:`Turn` (agent space) — ``hooks`` and ``capability``, run in the agent's roster order;
- :class:`Data` (the record) — ``schema``, its :class:`Erasure` and ``reserved_sdks``;
- :class:`Server` (core space) — ``routers``, ``lifespan`` (handed a :class:`ServerContext`; what it
  yields is the extension's state), ``config``, ``configure``, ``conversation_reads``;
- :class:`Console` (core space, launcher-facing) — console ``permissions`` and ``tools``;
- :class:`Policy` (core space, one contributor per slot) — ``identity``, ``access``, ``scope_source``,
  ``agent_assignment``;
- ``surfaces`` and ``channel`` (channel space);
- ``theme`` — a look for the chat and the admin console (:mod:`rb2.core.theme`).

A channel is declared under ``rb2.channels`` instead: available once installed, served
once an application adds it. A theme likewise, under ``rb2.themes``.

Storage: the extension id doubles as its **database module id**. An extension's tables live
under ``"<id>/<table>"`` in the server's one embedded database; it writes only its own
namespace and may read every module's tables (``core/*`` included — never the reverse: core
never reads extension tables except through the :class:`Erasure` seam).

**The extension id is a durable identifier; renames are unsupported**. It is the
feature's only name everywhere — the entry-point name, the ``features[id]`` config key, the
``ui.plugins`` entry, the disable/override key — and it is *persisted*: every row the extension
ever wrote lives under ``"<id>/..."``, replication envelopes carry that name, and the frontend
plugin is registered under it. Spell the id **once** per distribution, as one constant the entry
point, the ``Extension.id`` and the ``rb2.db.ModuleHandle`` all read; ``apply_schemas`` stamps
the distribution owning each module id and refuses a changed owner at boot.

Ordering: core-space and channel-space parts are applied in extension-id order (stable,
alphabetical); that order is not observable, and one server serves every agent. Agent-space parts
run in the **agent's declared order** — each agent may pin an :class:`ExtensionRoster`;
an agent that declares nothing gets every installed extension, alphabetically. An extension must
not depend on running before another: the turn's phase boundaries are the guarantees. Resource
lifespans are the explicit exception: ``lifespan_after`` orders resource acquisition and reverse
cleanup only, without changing turn-hook order.
"""

from __future__ import annotations

import importlib.metadata
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from .capability import CapabilityProvider
from .channel import Channel
from .console_permissions import ConsolePermission
from .discovery import unique_entry_points
from .hooks import TurnHooks

if TYPE_CHECKING:
    from fastapi import APIRouter

    from rb2.db import Database, ReadView, Schema, WriteView
    from rb2.history.retention import DependentConversation, Erased

    from .access import AccessPolicy
    from .assignment import AgentAssignment
    from .identity import IdentityContribution
    from .scopes import ScopeSource
    from .theme import Theme

logger = logging.getLogger("serve")

#: Entry-point group a feature distribution declares its extension factory under.
EXTENSION_GROUP = "rb2.extensions"

#: Entry-point group a channel distribution declares its channel factory under. A
#: channel is discovered here, never under :data:`EXTENSION_GROUP`: installing it makes it
#: *available* — ``app.add_channel("<id>")`` — and nothing is served until an application adds it.
CHANNEL_GROUP = "rb2.channels"

#: The one shape an extension id may take. It doubles as a Python identifier, a JSON key, a
#: table-namespace prefix and a filename stem — the strictest of those wins.
EXTENSION_ID_RE = re.compile(r"[a-z][a-z0-9_]*\Z")


def validate_extension_id(extension_id: str, *, parameter: str = "extension id") -> None:
    """Check the same id wherever an app declares or references an extension."""
    if not isinstance(extension_id, str) or not EXTENSION_ID_RE.fullmatch(extension_id):
        raise ValueError(f"{parameter} {extension_id!r} is not [a-z][a-z0-9_]*")


# --- the parts, grouped by who consumes them ------------------------------


class ConversationReads:
    """Core-space hooks on the conversation read paths. A read has no turn and no agent,
    so these run for every installed extension in id order — never the agent roster.

    - ``augment_conversation_list`` — awaited on ``GET /api/conversations`` with the
      :class:`rb2.db.Database`; returns the (possibly modified) payload. It may add
      ``payload["sections"]``: a list of ``{"id", "title", "conversations", "actions"?,
      "delete_hint"?, "placement"?, "collapsible"?, "collapsed"?, "searchable"?}`` — a named group
      the sidebar renders after the owned list (``placement: "after_owned"``, the default) or after
      the shared block (``"after_shared"``). Its ``conversations`` rows have core's row shape and
      are **moved**, not copied: remove them from ``payload["conversations"]``. ``actions`` narrows
      what the sidebar offers on the section's owned rows (any of ``"delete"``, ``"rename"``,
      ``"share"``; default ``["delete"]``); ``delete_hint`` is extra text in the delete
      confirmation; ``collapsible``/``collapsed`` make the heading a disclosure (the reader's own
      choice is remembered per section ``id``); ``searchable`` lets conversation search reach the
      rows. Append to an existing ``payload.get("sections", [])`` rather than replacing it.
    - ``augment_conversation`` — awaited on the single-conversation read with the database;
      returns the (possibly modified) payload.
    """

    async def augment_conversation_list(self, principal: Any, db: Database, payload: dict) -> dict:
        return payload

    async def augment_conversation(self, principal: Any, db: Database, payload: dict) -> dict:
        return payload


@dataclass(frozen=True)
class Turn:
    """Agent space: what an extension does around a turn and hands its model. Run in the agent's
    roster order; a feature flag switched off takes both out of every turn."""

    #: The turn lifecycle (:class:`~rb2.core.hooks.TurnHooks`).
    hooks: TurnHooks | None = None
    #: What the model gets each turn — tool specs and context blocks.
    capability: CapabilityProvider | None = None
    #: Allow a compatibility hook when the static feature payload says ``enabled: false``.
    #: A roster exclusion or an operator switching the feature off always takes precedence.
    hooks_when_unavailable: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class Erasure:
    """How an extension's rows follow an erase. Each callable runs inside the
    erase transaction with a :class:`rb2.db.WriteView` scoped to the extension.

    An extension that declares a ``schema`` declares an erasure, or says with
    :meth:`retained` why its rows outlive a tenant erase — never silently.
    """

    #: ``conversation(view, tenant_id, conversation_id)`` — delete or scrub every row about that
    #: conversation. Returns ``{table: rows}`` for the erase report, or an:
    #:class:`~rb2.history.retention.Erased` when it also *kept* rows.
    conversation: Callable[[WriteView, str, str], dict[str, int] | Erased | None] | None = None
    #: ``tenant(view, tenant_id)`` — delete every row about that tenant; returns ``{table: rows}``.
    tenant: Callable[[WriteView, str], dict[str, int]] | None = None
    #: ``dependents(view, tenant_id, conversation_id)`` with a **read-only** view: the
    #: conversations this extension derived from that one, so a person erasing the source can be
    #: asked whether to erase them too. Only conversations of this tenant the same user
    #: owns.
    dependents: Callable[[ReadView, str, str], list[DependentConversation]] | None = None
    #: Why this extension's rows deliberately survive a tenant erase, when ``tenant`` is ``None``.
    retains: str | None = None

    @classmethod
    def retained(cls, reason: str, **parts: Any) -> Erasure:
        """An erasure that keeps the extension's rows on a tenant erase, for the stated reason."""
        if not reason.strip():
            raise ValueError("Erasure.retained() needs the reason the rows are kept")
        return cls(retains=reason, **parts)


@dataclass(frozen=True)
class Data:
    """The record: the extension's tables and how they follow an erase. Applied in id order."""

    #: Its tables under ``"<id>/..."`` and data-format version, reconciled at boot by
    #: :func:`rb2.db.apply_schemas`. Extension code may read core tables; never the reverse.
    schema: Schema | None = None
    erasure: Erasure | None = None
    #: The ``sdk`` values this extension writes on conversations no agent may continue — a
    #: read-only copy such as a report excerpt. Spell them under ``ragbits.``.
    reserved_sdks: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServerContext:
    """What an extension's lifespan is handed: the server's resources, framework-free.
    Whatever the lifespan yields becomes the extension's **state** — what its routes reach with
    ``rb2.ext.http.ExtensionState`` and other lifespans with :meth:`state_of`."""

    #: The extension this lifespan belongs to.
    extension_id: str
    #: The server's one embedded :class:`rb2.db.Database`.
    db: Database
    #: The :class:`~rb2.core.runtime.AgentRuntime` serving every agent.
    runtime: Any
    #: The server's tracked background tasks (``.spawn(coro)``), joined at shutdown.
    background_tasks: Any
    #: The host's ASGI application — the escape hatch for a part that still needs it. New code
    #: reaches its own state through :attr:`ServerContext` and ``ExtensionState`` instead.
    app: Any = None
    _states: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def state_of(self, extension_id: str) -> Any:
        """The state another extension's lifespan yielded. Only an extension this one names in
        ``Server.lifespan_after`` is guaranteed to have started; anything else raises."""
        try:
            return self._states[extension_id]
        except KeyError:
            raise LookupError(
                f"extension {extension_id!r} has no state yet — name it in lifespan_after, or it yields none"
            ) from None


#: ``lifespan(ctx)`` — an async context manager factory; what it yields is the extension's state.
Lifespan = Callable[[ServerContext], AbstractAsyncContextManager[Any]]


@dataclass(frozen=True)
class Server:
    """Core space: the channel-neutral HTTP API over the runtime and the server's lifetime.
    Applied in extension-id order."""

    routers: tuple[APIRouter, ...] = ()
    #: Entered inside the server's lifespan, after the database opens.
    lifespan: Lifespan | None = None
    #: Lifespans that must start before this one — resource ownership only.
    lifespan_after: tuple[str, ...] = ()
    #: Feature-config payload served under ``features[id]`` (``None`` → ``{}``); evaluated once at
    #: build and public — only static capability data belongs here.
    config: Callable[[], dict] | None = None
    #: Boot-time validation / app introspection, called with the :class:`RagbitsApp` when the app is
    #: built through one.
    configure: Callable[[Any], None] | None = None
    #: Hooks on the conversation read paths.
    conversation_reads: ConversationReads | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "routers", tuple(self.routers))
        object.__setattr__(self, "lifespan_after", tuple(self.lifespan_after))


@dataclass(frozen=True)
class Console:
    """Core space, launcher-facing: administrative actions and operator tools."""

    #: Console actions, each ``admin:<id>:<action>``, published to the launcher's catalogue.
    permissions: tuple[ConsolePermission, ...] = ()
    #: A ``rb2.ToolCatalog`` the console's Tools page lists after the application's own.
    tools: Any = None
    #: Self-contained HTML rendered in an isolated frame on the launcher's Plugins page.
    panel: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "permissions", tuple(self.permissions))


@dataclass(frozen=True)
class Policy:
    """Core space, at most one per slot across the installed set: who is calling, who may reach a
    conversation they do not own, and which scopes a caller holds.
    Two contributors to one slot is a boot error; a policy part cannot be feature-flagged."""

    identity: Callable[[], IdentityContribution] | None = None
    access: Callable[[], AccessPolicy] | None = None
    scope_source: Callable[[], ScopeSource] | None = None
    #: Which agent a new conversation is pinned to. The one policy slot that follows its
    #: extension's feature flag: switched off, the request's own choice stands.
    agent_assignment: Callable[[], AgentAssignment] | None = None


@runtime_checkable
class ExtensionSource(Protocol):
    """A configured object that is not itself an :class:`Extension` but produces one — a catalog an
    application keeps adding to (``conns = connections(); conns.add(...)``). ``use`` and
    ``configure`` call :meth:`as_extension` once per declaration during registration."""

    def as_extension(self) -> Extension: ...


class Extension:
    """Everything one installed feature contributes to the server: an id and its parts, grouped by
    who consumes them. See the module docstring.

    ``Extension(id, turn=Turn(...), data=Data(...), server=Server(...), console=Console(...),
    policy=Policy(...), surfaces={...}, channel=..., theme=...)``. The grouped contributions also have
    read-only flat properties.
    """

    __slots__ = ("id", "turn", "data", "server", "console", "policy", "surfaces", "channel", "theme", "source")

    def __init__(
        self,
        id: str,
        *,
        turn: Turn | None = None,
        data: Data | None = None,
        server: Server | None = None,
        console: Console | None = None,
        policy: Policy | None = None,
        surfaces: Mapping[str, Any] | None = None,
        channel: Channel | None = None,
        theme: Theme | None = None,
    ) -> None:
        self.id = id
        self.turn = turn or Turn()
        self.data = data or Data()
        self.server = server or Server()
        self.console = console or Console()
        self.policy = policy or Policy()
        self.surfaces = dict(surfaces or {})
        self.channel = channel
        self.theme = theme
        #: The configured object this extension was produced from — an :class:`ExtensionSource`
        #: such as a connection catalog — set by core; ``None`` for an extension built directly.
        self.source: ExtensionSource | None = None

    @property
    def hooks(self) -> TurnHooks | None:
        return self.turn.hooks

    @property
    def capability(self) -> CapabilityProvider | None:
        return self.turn.capability

    @property
    def schema(self) -> Schema | None:
        return self.data.schema

    @property
    def reserved_sdks(self) -> tuple[str, ...]:
        return self.data.reserved_sdks

    @property
    def on_erase(self) -> Callable[[WriteView, str, str], dict[str, int] | Erased | None] | None:
        return self.data.erasure.conversation if self.data.erasure else None

    @property
    def on_tenant_erase(self) -> Callable[[WriteView, str], dict[str, int]] | None:
        return self.data.erasure.tenant if self.data.erasure else None

    @property
    def dependents(self) -> Callable[[ReadView, str, str], list[DependentConversation]] | None:
        return self.data.erasure.dependents if self.data.erasure else None

    @property
    def routers(self) -> list[APIRouter]:
        return list(self.server.routers)

    @property
    def lifespan(self) -> Lifespan | None:
        return self.server.lifespan

    @property
    def lifespan_after(self) -> tuple[str, ...]:
        return self.server.lifespan_after

    @property
    def config(self) -> Callable[[], dict] | None:
        return self.server.config

    @property
    def configure(self) -> Callable[[Any], None] | None:
        return self.server.configure

    @property
    def conversation_reads(self) -> ConversationReads | None:
        return self.server.conversation_reads

    @property
    def console_permissions(self) -> tuple[ConsolePermission, ...]:
        return self.console.permissions

    @property
    def console_tools(self) -> Any:
        return self.console.tools

    @property
    def identity(self) -> Callable[[], IdentityContribution] | None:
        return self.policy.identity

    @property
    def access(self) -> Callable[[], AccessPolicy] | None:
        return self.policy.access

    @property
    def scope_source(self) -> Callable[[], ScopeSource] | None:
        return self.policy.scope_source

    @property
    def agent_assignment(self) -> Callable[[], AgentAssignment] | None:
        return self.policy.agent_assignment

    def __repr__(self) -> str:
        parts = [f"id={self.id!r}"]
        for group in ("turn", "data", "server", "console", "policy"):
            value = getattr(self, group)
            if value != type(value)():
                parts.append(f"{group}={value!r}")
        if self.surfaces:
            parts.append(f"surfaces={sorted(self.surfaces)!r}")
        if self.channel is not None:
            parts.append(f"channel={self.channel!r}")
        return f"Extension({', '.join(parts)})"


def as_extension(obj: Extension | ExtensionSource) -> Extension:
    """``obj`` itself, or the extension an :class:`ExtensionSource` produces."""
    if isinstance(obj, Extension):
        return obj
    if isinstance(obj, ExtensionSource):
        produced = obj.as_extension()
        if not isinstance(produced, Extension):
            raise TypeError(f"{type(obj).__name__}.as_extension() returned {type(produced).__name__}, not Extension")
        if produced.source is None:
            object.__setattr__(produced, "source", obj)
        return produced
    raise TypeError(f"expected an Extension or an ExtensionSource, got {type(obj).__name__}")


def inert(extension_id: str) -> Extension:
    """An installed feature that needs configuration and has none yet: its entry point
    answers this until the application hands over the configured extension. No routes, no hooks,
    no lifespan — only ``features[id]`` as ``{"enabled": false}``, so a reader can tell "installed,
    not configured" from "not installed"."""
    return Extension(extension_id, server=Server(config=lambda: {"enabled": False}))


def normalize_extensions(extensions: Mapping[str, Extension]) -> dict[str, Extension]:
    """Validate an extension map and return an id-sorted copy.

    The mapping key is not an alias: it is the extension's public identity used by overrides,
    disabling, feature config, ordering, and diagnostics. Accepting a different key from the
    object's ``id`` makes those surfaces disagree, so reject it at the construction boundary.
    """
    normalized: dict[str, Extension] = {}
    for registered_id, given in extensions.items():
        if not isinstance(given, (Extension, ExtensionSource)):
            raise TypeError(f"extension {registered_id!r} is {type(given).__name__}, not Extension")
        extension = as_extension(given)
        validate_extension_id(extension.id)
        if registered_id != extension.id:
            raise ValueError(f"extension map key {registered_id!r} does not match Extension.id {extension.id!r}")
        seen_permissions: set[str] = set()
        for permission in extension.console_permissions:
            if not permission.id.startswith(f"admin:{extension.id}:"):
                raise ValueError(f"{extension.id}: console permission {permission.id!r} must belong to its extension")
            if permission.id in seen_permissions:
                raise ValueError(f"{extension.id}: duplicate console permission {permission.id!r}")
            seen_permissions.add(permission.id)
        normalized[extension.id] = extension
    return dict(sorted(normalized.items()))


def installed_extension_ids() -> set[str]:
    """The ids every installed distribution declares, without loading a single factory — what a
    surface key or a roster pin is checked against when the resolved set is narrower than the
    installed one (a disabled channel, a test pinning a subset)."""
    return {ep.name for ep in importlib.metadata.entry_points(group=EXTENSION_GROUP)}


def installed_channel_ids() -> set[str]:
    """The ids of every installed channel — what a surface key is checked against."""
    return {ep.name for ep in importlib.metadata.entry_points(group=CHANNEL_GROUP)}


def load_channel(channel_id: str) -> Any:
    """The installed channel ``channel_id``'s default — its zero-argument factory, called. What
    ``app.add_channel("<id>")`` adds; a channel configured in code is added as the object itself."""
    found = unique_entry_points(CHANNEL_GROUP, name=channel_id)
    if not found:
        raise ValueError(
            f"no installed channel {channel_id!r} (installed: {sorted(installed_channel_ids())}) — "
            "install its distribution, or add the configured channel object"
        )
    channel = found[0].load()()
    if getattr(channel, "id", None) != channel_id:
        raise ValueError(f"channel entry point {channel_id!r} must return a channel with the same id")
    return channel


def discover_extensions() -> dict[str, Extension]:
    """Load every installed ``rb2.extensions`` entry point, keyed and sorted by extension id.

    A factory that raises is a hard error — a broken installed feature must fail at boot, naming
    itself. A stale entry point whose own module was removed is skipped so an environment awaiting
    its next sync can still boot."""
    extensions: dict[str, Extension] = {}
    for ep in unique_entry_points(EXTENSION_GROUP):
        try:
            factory = ep.load()
        except ModuleNotFoundError as exc:
            if exc.name != ep.module.partition(".")[0]:
                raise
            logger.warning("skipping stale extension entry point %r: %s", ep.name, exc)
            continue
        produced = factory()
        if not isinstance(produced, (Extension, ExtensionSource)):
            raise TypeError(f"extension entry point {ep.name!r} returned {type(produced).__name__}, not Extension")
        extension = as_extension(produced)
        if extension.channel is not None:
            raise ValueError(
                f"extension entry point {ep.name!r} contributes a channel: a channel is declared under the "
                f"{CHANNEL_GROUP!r} entry-point group and is off until an application adds it"
            )
        if extension.theme is not None:
            raise ValueError(
                f"extension entry point {ep.name!r} contributes a theme: a theme is declared under the "
                "'rb2.themes' entry-point group and is worn only once an application adds it"
            )
        if ep.name != extension.id:
            raise ValueError(
                f"extension entry point {ep.name!r} returned Extension.id {extension.id!r}; "
                "the entry-point name and extension id must match"
            )
        if extension.id in extensions:
            raise ValueError(f"duplicate extension id {extension.id!r} (entry point {ep.name!r})")
        extensions[extension.id] = extension
    return normalize_extensions(extensions)


def extension_distribution(extension_id: str) -> str | None:
    """The distribution that declares ``extension_id``'s entry point — the owner ``apply_schemas``
    stamps next to the module's format version. ``None`` for an extension no installed
    distribution declares (a ``use()``-only object, a test double)."""
    for ep in unique_entry_points(EXTENSION_GROUP, name=extension_id):
        dist = getattr(ep, "dist", None)
        if dist is not None:
            return dist.name
    return None


def surface_extension_ids(extensions: Mapping[str, Extension], channel_id: str) -> list[str]:
    """The ids of extensions contributing a surface to ``channel_id``, in id order — what the web
    channel serves as ``ui.plugins``."""
    return [ext.id for ext in extensions.values() if channel_id in ext.surfaces]


def warn_unknown_surfaces(extensions: Mapping[str, Extension], installed: Iterable[str]) -> None:
    """Log every surface key that names no installed extension (a warning, never an
    error — a surface for a channel this deployment merely does not *enable* is the normal
    multi-channel state, so the check is against what is installed, not what is enabled)."""
    known = set(installed) | set(extensions)
    for ext in extensions.values():
        for key in ext.surfaces:
            if key not in known:
                logger.warning(
                    "extension %r declares a surface for %r, which no installed extension declares — "
                    "it will never be served (a typo?)",
                    ext.id,
                    key,
                )


# --- the agent-space roster ---------------------------------------------------------

#: Where an agent's roster puts every installed extension it did not pin: ``"after"`` the pinned
#: block (the default), ``"before"`` it, or ``"skip"`` — not in this agent's agent space at all.
RestPlacement = Literal["before", "after", "skip"]


@dataclass(frozen=True)
class ExtensionRoster:
    """Which extensions are in one agent's **agent space**, and in what order.

    ``extensions`` is a partial pin: those ids run first, in that order, for every agent-space
    part — each ``TurnHooks`` phase (reverse on exit, so ``turn_scope`` nesting is expressible) and
    the capability merge, where the order decides which extension's tool wins a name collision and
    how context blocks line up in the prompt. ``rest`` places every installed extension the pin
    does not name, alphabetically: ``"after"`` (default) or ``"before"`` the pinned block, or
    ``"skip"``, which makes the pin a whitelist.

    ``"skip"`` excludes from **agent space only**: an unlisted extension runs no hooks and merges
    no capability for this agent's turns, but keeps its routers, its channel, its surfaces, its
    config and its schema — it is loaded and serving while invisible to this agent's turns. A
    roster declares the *agent's* roster, never the server's, so it can never unmount a channel or
    take an HTTP API offline; ``RagbitsApp.disable()`` / ``RAGBITS_DISABLE_EXTENSIONS`` remain the only
    knobs that remove an extension outright.

    A pin naming an id that is not installed is a boot error (:meth:`order`): under ``"skip"`` a
    typo would otherwise silently shrink the roster.
    """

    extensions: tuple[str, ...] = ()
    rest: RestPlacement = "after"

    def __post_init__(self) -> None:
        if self.rest not in ("before", "after", "skip"):
            raise ValueError(f"rest must be 'before', 'after' or 'skip', got {self.rest!r}")
        seen: set[str] = set()
        if isinstance(self.extensions, (str, bytes)):
            raise TypeError("extensions must be a sequence of ids")
        for index, ext_id in enumerate(self.extensions):
            validate_extension_id(ext_id, parameter=f"extensions[{index}]")
            if ext_id in seen:
                raise ValueError(f"extension {ext_id!r} is pinned twice")
            seen.add(ext_id)

    @classmethod
    def only(cls, *extensions: str) -> ExtensionRoster:
        """Exactly these extensions, in this order — every other installed one is skipped
        (``rest="skip"``). ``Roster.only()`` with no ids is an agent space with no extensions."""
        return cls(extensions=extensions, rest="skip")

    @classmethod
    def first(cls, *extensions: str) -> ExtensionRoster:
        """These extensions first, in this order, then every other installed one (``rest="after"``)."""
        return cls(extensions=extensions, rest="after")

    @classmethod
    def last(cls, *extensions: str) -> ExtensionRoster:
        """Every other installed extension first, then these, in this order (``rest="before"``)."""
        return cls(extensions=extensions, rest="before")

    @property
    def declared(self) -> bool:
        """Whether this roster says anything at all — an undeclared one is every installed
        extension, alphabetically, which is what a bare server gets too."""
        return bool(self.extensions) or self.rest != "after"

    def order(self, extensions: Mapping[str, Extension], *, agent: str | None = None) -> list[Extension]:
        """Resolve against the resolved extension set: the agent-space extensions, in this agent's
        order. Raises ``ValueError`` naming the agent and the id for a pin that is not installed."""
        missing = [ext_id for ext_id in self.extensions if ext_id not in extensions]
        if missing:
            who = f"agent {agent!r}" if agent else "an agent"
            raise ValueError(
                f"{who} pins extension(s) {missing} that are not installed (installed: "
                f"{sorted(extensions)}). Install the distribution, or drop the id from `extensions=`."
            )
        pinned = [extensions[ext_id] for ext_id in self.extensions]
        if self.rest == "skip":
            return pinned
        rest = [ext for ext_id, ext in sorted(extensions.items()) if ext_id not in self.extensions]
        return rest + pinned if self.rest == "before" else pinned + rest


#: The public name an app author writes: ``rb2.Roster.only("skills", "memory")``.
Roster = ExtensionRoster


def roster_from(extensions: Sequence[str] | None = None, rest: RestPlacement = "after") -> ExtensionRoster:
    """The ``app.agent`` keywords as a roster (``extensions=None`` is an undeclared pin)."""
    if isinstance(extensions, (str, bytes)):
        raise TypeError("extensions must be a sequence of ids")
    return ExtensionRoster(extensions=tuple(extensions) if extensions is not None else (), rest=rest)


def resolve_roster(
    roster: ExtensionRoster | None,
    extensions: Sequence[str] | None = None,
    rest: RestPlacement | None = None,
) -> ExtensionRoster:
    """One registration's roster from either ``roster=`` or the ``extensions=`` / ``rest=``
    keywords — never both, which is a ``TypeError`` naming the parameters."""
    if roster is None:
        return roster_from(extensions, "after" if rest is None else rest)
    if not isinstance(roster, ExtensionRoster):
        raise TypeError(f"roster must be an rb2.Roster, got {type(roster).__name__}")
    if extensions is not None or rest is not None:
        raise TypeError("pass roster= or extensions=/rest=, not both")
    return roster


def resolve_identity(extensions: Mapping[str, Extension]) -> IdentityContribution | None:
    """The one identity contribution among these extensions, or ``None`` if none contributes.

    Two contributors is a boot error naming both: their providers would have to be concatenated in
    *some* order, and the alphabetical rule the rest of the extension system runs on is exactly the
    wrong tiebreak for a chain where order decides which credential wins. Better to refuse the boot
    than to pick silently — and when a genuine second implementation appears, this error is where
    precedence gets designed with two real cases in hand.
    """
    # Collected as (id, factory) pairs rather than as extensions, so the factory below is
    # non-optional by construction instead of by a narrowing a type checker has to reconstruct.
    contributors: list[tuple[str, Callable[[], IdentityContribution]]] = []
    for ext in extensions.values():
        if (factory := ext.identity) is not None:
            contributors.append((ext.id, factory))
    if not contributors:
        return None
    if len(contributors) > 1:
        names = ", ".join(sorted(ext_id for ext_id, _ in contributors))
        raise ValueError(
            f"extensions {names} both contribute identity, and provider precedence decides which "
            "credential authenticates a request — install only one, or disable the others."
        )
    return contributors[0][1]()
