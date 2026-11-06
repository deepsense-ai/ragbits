"""The serve-extension seam: how an installed feature distribution plugs into the core server.

A feature (feedback, shares, auth, observability, ...) ships as its own distribution and declares
one entry point in the ``rb2.extensions`` group::

    [project.entry-points."rb2.extensions"]
    feedback = "rb2.feedback:extension"

The value is a **zero-argument factory** returning an :class:`Extension`. Installing the
distribution makes it discoverable: ``build_fastapi_app`` resolves installed factories, app
overrides and disable switches, then configures and wires their parts. An extension may enable
itself by default or require feature-specific configuration before it offers usable behavior.
Everything an extension contributes is declarative — routers, a storage :class:`rb2.db.Schema`,
config, a :class:`~rb2.core.channel.Channel`,
a :class:`~rb2.core.capability.CapabilityProvider`, per-channel surfaces — except
:class:`~rb2.core.hooks.TurnHooks`, the one deep seam into the turn lifecycle.

An extension's parts fall into three **spaces**, named by who consumes them (ADR 0020):
*agent space* (``hooks``, ``schema``, ``on_erase``, ``capability`` — the turn lifecycle and the
erase transaction), *core space* (``routers``, ``config``, ``configure``, ``lifespan``, ``identity``,
``console_tools`` — the HTTP API over the runtime, channel-neutral) and *channel space*
(``surfaces``, ``channel`` — what the extension contributes to a surface users talk through, or the
surface itself).

Storage: the extension id doubles as its **database module id**. An extension's tables live
under ``"<id>/<table>"`` in the server's one embedded database; it writes only its own
namespace and may read every module's tables (``core/*`` included — never the reverse: core
never reads extension tables except through the :attr:`Extension.on_erase` seam).

**The extension id is a durable identifier; renames are unsupported** (ADR 0020). It is the
feature's only name everywhere — the entry-point name, the ``features[id]`` config key, the
``ui.plugins`` entry, the disable/override key — and it is *persisted*: every row the extension
ever wrote lives under ``"<id>/..."``, replication envelopes carry that name, and the frontend
plugin is registered under it. Changing an id is a data migration nothing in the tree provides.
Spell the id **once** per distribution, as one constant the entry point, the ``Extension.id`` and
the ``rb2.db.ModuleHandle`` all read; ``apply_schemas`` stamps the distribution owning each
module id and refuses a changed owner at boot. Custom event naming is not the id's business:
``ragbits.*`` events are governed by ADR 0001, and an extension may prefix its own or not.

Ordering: core-space and channel-space parts are applied in extension-id order (stable,
alphabetical); that order is not observable, and one server serves every agent. Agent-space parts
run in the **agent's declared order** — each agent may pin an :class:`ExtensionRoster` on
``init_agent`` (ADR 0038); an agent that declares nothing gets every installed extension,
alphabetically. An extension must not depend on running before another: the turn's phase
boundaries (all ``before_turn``, then capabilities, the stream, ``in_commit``, ``after_commit``)
are the guarantees. Resource lifespans are the explicit exception: ``lifespan_after`` orders
resource acquisition and reverse cleanup only (ADR 0137), without changing turn-hook order.
"""

from __future__ import annotations

import importlib.metadata
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from .capability import CapabilityProvider
from .channel import Channel
from .console_permissions import ConsolePermission
from .hooks import TurnHooks

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI
    from rb2.db import ReadView, Schema, WriteView

    from rb2.history.retention import DependentConversation, Erased

    from .access import AccessPolicy
    from .identity import IdentityContribution
    from .scopes import ScopeSource

logger = logging.getLogger("serve")

#: Entry-point group a feature distribution declares its extension factory under.
EXTENSION_GROUP = "rb2.extensions"

#: The one shape an extension id may take. It doubles as a Python identifier, a JSON key, a
#: table-namespace prefix and a filename stem — the strictest of those wins.
EXTENSION_ID_RE = re.compile(r"[a-z][a-z0-9_]*\Z")


@dataclass
class Extension:
    """Everything one installed feature contributes to the server. See the module docstring."""

    #: The durable identifier (module docstring): persisted in storage, never renamed.
    id: str
    #: The extension's storage declaration: its tables (created at boot under the
    #: ``"<id>/..."`` namespace) and data-format version, reconciled by
    #: :func:`rb2.db.apply_schemas` in the app lifespan. Replaces the old ``sql_dir`` of
    #: ``.sql`` migrations. Extension code may read core tables; never the reverse.
    schema: Schema | None = None
    #: Called inside the erase transaction when a conversation's content is erased, with a
    #: :class:`rb2.db.WriteView` scoped to this extension: delete/scrub every row the
    #: extension keeps about ``(tenant_id, conversation_id)``. Returns ``{table: rows}`` counts
    #: for the erase report (or an :class:`~rb2.history.retention.Erased`, when it also *kept*
    #: rows — ADR 0063). This is how core erases data it is not allowed to touch directly.
    on_erase: Callable[[WriteView, str, str], dict[str, int] | Erased | None] | None = None
    #: Names the conversations this extension derived from a source conversation, so a person
    #: erasing the source can be asked whether to erase them too (ADR 0184). Called as
    #: ``dependents(view, tenant_id, conversation_id)`` with a **read-only** :class:`rb2.db.ReadView`
    #: (inside the erase too): answer from the extension's own index. Return only conversations of this tenant
    #: that the same user owns; core drops the ones that are gone and refuses an erase naming a
    #: stranger's. Runs in the listing route and again, under the exclusive writer, inside the erase
    #: transaction the person opted in to, so the answer is never stale. ``None`` — the usual
    #: case — means the extension derives no conversations.
    dependents: Callable[[ReadView, str, str], list[DependentConversation]] | None = None
    #: The ``sdk`` values this extension writes on conversations that no agent may continue — a
    #: read-only copy such as a report excerpt (ADR 0185). The runtime refuses a turn on a
    #: conversation pinned to one of them (``read_only``) before it looks up an adapter, and refuses
    #: to open with an agent registered under one, so a reserved name can never become servable.
    #: Spell them under ``ragbits.``, a namespace an application's own agents do not use.
    reserved_sdks: tuple[str, ...] = ()
    #: Called inside the **tenant** erase transaction, with a :class:`rb2.db.WriteView` scoped to
    #: this extension: delete every row the extension keeps about ``tenant_id``. Returns
    #: ``{table: rows}`` for the erase report, like :attr:`on_erase`.
    #:
    #: **Optional, and its absence is the status quo.** An extension that does not declare it keeps
    #: today's behaviour — its rows survive a tenant erase, because ``delete_tenant`` sweeps core's
    #: tables and cannot know an extension's (ADR 0059). Declaring it is how a namespace opts into
    #: being reachable by a tenant deletion; ``feedback``, ``bugreports``, ``connections`` and
    #: ``settings`` have not yet, and each is its own change.
    on_tenant_erase: Callable[[WriteView, str], dict[str, int]] | None = None
    routers: list[APIRouter] = field(default_factory=list)
    hooks: TurnHooks | None = None
    #: What this extension hands the *model* each turn — tool specs and context blocks
    #: (ADR 0038). Resolved by the runtime after every ``before_turn``, in the agent's
    #: extension order (ADR 0038), and merged into ``TurnContext.capabilities`` for every
    #: adapter to read. Not a hook: hooks are lifecycle, a capability is what the model gets.
    #: ``None`` for an extension the model never sees.
    capability: CapabilityProvider | None = None
    #: Channel-space contributions, keyed by the **channel's** extension id (ADR 0020). The
    #: value type is the channel's to define, not core's — ``surfaces={"web":
    #: WebSurface(ui_dir=...)}`` (:mod:`rb2.web.surface`) is a frontend plugin compiled into the
    #: chat SPA at deploy time. Only an enabled channel reads its key; a key naming a channel this
    #: deployment does not run is ignored (the normal state of a multi-channel extension), and a
    #: key matching no installed extension at all is a boot warning (almost certainly a typo).
    surfaces: dict[str, Any] = field(default_factory=dict)
    #: Feature-config payload served under ``/api/config["features"][id]`` (``None`` -> ``{}``).
    #: Key presence is how the frontend learns the feature is on. Evaluated once at app build —
    #: this is a public, unauthenticated payload; only static capability data belongs here.
    config: Callable[[], dict] | None = None
    #: Boot-time validation / app introspection, called with the :class:`RagbitsApp` when the app
    #: is built through one (``RagbitsApp.fastapi()``); not called for a bare ``build_fastapi_app``.
    configure: Callable[[Any], None] | None = None
    #: Optional lifespan context entered inside the FastAPI lifespan (cleanup loops etc.).
    lifespan: Callable[[FastAPI], Any] | None = None
    #: How this extension recognizes callers: a zero-argument factory returning an
    #: :class:`rb2.core.identity.IdentityContribution` (its ordered identity providers, and
    #: optionally the user directory core renders shares from). ``None`` — the usual case — means
    #: the extension has nothing to say about who is calling.
    #:
    #: **Core space** (ADR 0020): it produces the principal ``/api/conversations``, ``/blobs``
    #: and shares authorize against — ``rb2.serve`` routes over the runtime, channel-neutral —
    #: which is precisely what that ADR meant by naming ``rb2-auth`` the HTTP API's principal
    #: producer. ADR 0039 makes it a slot rather than a direct import.
    #:
    #: **At most one installed extension may set this** (see :func:`resolve_identity`). Every
    #: other core-space part is applied in alphabetical id order precisely because an extension
    #: must not depend on running before another; identity providers are the exception that proves
    #: it, since their order *is* a security property. Rather than invent a priority scheme for the
    #: single implementation that exists, two contributors is a boot error, and the one contributor
    #: states its own precedence by the order of the sequence it returns.
    identity: Callable[[], IdentityContribution] | None = None
    #: How this extension decides who may reach a conversation it does not own: a zero-argument
    #: factory returning an :class:`rb2.core.access.AccessPolicy`. ``None`` — the usual case —
    #: means the extension has nothing to say about access, and core's owner-only default stands.
    #:
    #: **Core space** (ADR 0020, ADR 0059): it answers for ``/api/conversations``, ``/blobs`` and
    #: the write gate on a turn — the routes over the runtime, channel-neutral. Deliberately not a
    #: :class:`~rb2.core.hooks.TurnHooks` method: hooks are many, ordered and per agent, and an
    #: agent's roster could drop one with ``rest="skip"``, silently disabling authorization for
    #: that agent's turns while the routes kept serving.
    #:
    #: **At most one installed extension may set this** (see
    #: :func:`~rb2.core.access.resolve_access`) — the same rule, for the same reason, as
    #: :attr:`identity`.
    access: Callable[[], AccessPolicy] | None = None
    #: How this extension decides what a caller may reach: a zero-argument factory returning a
    #: :class:`rb2.core.scopes.ScopeSource`. ``None`` — the usual case — means the extension has
    #: nothing to say about scopes, and every gate reading them withholds (fail closed).
    #:
    #: **Core space** (ADR 0020, ADR 0103): the answer serves a route of any extension and the
    #: per-turn capability filter alike, which is why it is a slot rather than an import — a
    #: connection or a skill knows it is gated without knowing who decides.
    #:
    #: **At most one installed extension may set this** (see
    #: :func:`~rb2.core.scopes.resolve_scopes`) — the same rule, for the same reason, as
    #: :attr:`identity`.
    scope_source: Callable[[], ScopeSource] | None = None
    #: The surface this extension lets users talk through (ADR 0034) — at most one per
    #: extension, identified by the extension's own id. ``None`` for a feature that is not a
    #: channel (most of them).
    channel: Channel | None = None
    #: Lifespans that must start before this one (ADR 0137). Dependencies must be enabled
    #: extensions with lifespans. This affects resource ownership only, never turn-hook order.
    lifespan_after: tuple[str, ...] = ()
    #: Console actions owned by this extension, published to the launcher's permission catalogue.
    console_permissions: tuple[ConsolePermission, ...] = ()
    #: The tools this extension lets an operator list and call from the launcher console's Tools
    #: page (ADR 0241): a ``rb2.ToolCatalog`` — ``tools()`` and ``bind(name, operator)``, often a
    #: ``rb2.DeclaredToolCatalog``. ``rb2.tool_console()`` lists it after the application's own
    #: catalog. **Core space**; ``None`` — the usual case — contributes nothing to the console.
    console_tools: Any = None


def normalize_extensions(extensions: Mapping[str, Extension]) -> dict[str, Extension]:
    """Validate an extension map and return an id-sorted copy.

    The mapping key is not an alias: it is the extension's public identity used by overrides,
    disabling, feature config, ordering, and diagnostics. Accepting a different key from the
    object's ``id`` makes those surfaces disagree, so reject it at the construction boundary.
    """
    normalized: dict[str, Extension] = {}
    for registered_id, extension in extensions.items():
        if not isinstance(extension, Extension):
            raise TypeError(f"extension {registered_id!r} is {type(extension).__name__}, not Extension")
        if not isinstance(extension.id, str) or not EXTENSION_ID_RE.fullmatch(extension.id):
            raise ValueError(
                f"extension id {extension.id!r} is not [a-z][a-z0-9_]* — the id doubles as the "
                "features key, the ui.plugins entry, and the storage module id"
            )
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


def discover_extensions() -> dict[str, Extension]:
    """Load every installed ``rb2.extensions`` entry point, keyed and sorted by extension id.

    A factory that raises is a hard error — a broken installed feature must fail at boot, naming
    itself. A stale entry point whose own module was removed is skipped so an environment awaiting
    its next sync can still boot."""
    extensions: dict[str, Extension] = {}
    for ep in sorted(importlib.metadata.entry_points(group=EXTENSION_GROUP), key=lambda e: e.name):
        try:
            factory = ep.load()
        except ModuleNotFoundError as exc:
            if exc.name != ep.module.partition(".")[0]:
                raise
            logger.warning("skipping stale extension entry point %r: %s", ep.name, exc)
            continue
        extension = factory()
        if not isinstance(extension, Extension):
            raise TypeError(f"extension entry point {ep.name!r} returned {type(extension).__name__}, not Extension")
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
    for ep in importlib.metadata.entry_points(group=EXTENSION_GROUP, name=extension_id):
        dist = getattr(ep, "dist", None)
        if dist is not None:
            return dist.name
    return None


def surface_extension_ids(extensions: Mapping[str, Extension], channel_id: str) -> list[str]:
    """The ids of extensions contributing a surface to ``channel_id``, in id order — what the web
    channel serves as ``ui.plugins``."""
    return [ext.id for ext in extensions.values() if channel_id in ext.surfaces]


def warn_unknown_surfaces(extensions: Mapping[str, Extension], installed: Iterable[str]) -> None:
    """Log every surface key that names no installed extension (ADR 0020: a warning, never an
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


# --- the agent-space roster (ADR 0038) ---------------------------------------------------------

#: Where an agent's roster puts every installed extension it did not pin: ``"after"`` the pinned
#: block (the default), ``"before"`` it, or ``"skip"`` — not in this agent's agent space at all.
RestPlacement = Literal["before", "after", "skip"]


@dataclass(frozen=True)
class ExtensionRoster:
    """Which extensions are in one agent's **agent space**, and in what order (ADR 0038).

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
        for ext_id in self.extensions:
            if ext_id in seen:
                raise ValueError(f"extension {ext_id!r} is pinned twice")
            seen.add(ext_id)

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


def roster_from(extensions: Sequence[str] | None = None, rest: RestPlacement = "after") -> ExtensionRoster:
    """The ``init_agent`` keywords as a roster (``extensions=None`` is an undeclared pin)."""
    return ExtensionRoster(extensions=tuple(extensions or ()), rest=rest)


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
