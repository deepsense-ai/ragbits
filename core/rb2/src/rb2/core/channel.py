"""The channel seam: the surface a user talks to an agent through (ADR 0034).

A channel is an **extension part**, not a parallel seam: an :class:`~rb2.core.extension.Extension`
contributes at most one :class:`Channel`, identified by the extension's own id. The web channel
(``rb2.web`` — the chat SPA and ``/api/config``) is the first instance and ships
in-wheel; a Slack-style surface would be a second one. None is on by default: an application names
the channels it serves with ``RagbitsApp.add_channel`` and reads one back with ``RagbitsApp.channel(id)``
(ADR 0168). ``POST /agui`` is no channel's — ``rb2.serve`` serves it on every server.

A channel never touches ``app.state``, never imports ``build_fastapi_app`` and never reaches a
route: the :class:`~rb2.core.runtime.AgentRuntime` it is handed is its entire import surface.
Both callables take the runtime as a **parameter**, so a channel is constructible and testable
with a runtime and no ASGI app at all.

A channel may also ``describe`` itself to the launcher console's Channels page (ADR 0181): what it
is configured with, the URLs another system must be told, the files it generates for that system
(a Slack app manifest) and what is wrong with it. A description never carries a credential —
:meth:`ChannelFact.credential` says whether one is set, nothing more.

A channel whose medium has shared locations — a Slack channel, a group DM — may list them in its
description and ``administer`` them (ADR 0198): the console relays an operator's
:class:`ChannelAction` (enable a location, change its access, bind a connection to it), stamped with the
operator the launcher authenticated, and the channel answers or refuses with a sentence
(:class:`ChannelActionRefused`). Administration is the console's alone: nobody speaking *in* a location
can change what it may reach.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .runtime import AgentRuntime


@dataclass
class Channel:
    """What one extension contributes as a surface. Either capability, or both.

    ``mount(runtime, app)`` registers routes on the HTTP app — the web SPA and ``/api/config``, or an
    inbound webhook surface. ``start(runtime)`` is a long-lived task entered for the server's
    lifetime — a socket-mode style outbound connection with no public URL; it is awaited in the
    app lifespan and cancelled on shutdown. ``app_dir`` names the host SPA source this channel
    serves, which ``ragbits-ui build`` composes extension UIs into (ADR 0034 — declared by the
    enabled channel, not hardcoded).

    ``FastAPI`` is a type-only name here: core defines the seam and never calls ``mount`` —
    ``rb2.serve`` does (ADR 0037).
    """

    mount: Callable[[AgentRuntime, FastAPI], Any] | None = None
    start: Callable[[AgentRuntime], Awaitable[None]] | None = None
    app_dir: Path | None = None
    #: What the console shows about this channel (ADR 0181); a channel without one is listed by its id.
    describe: Callable[[AgentRuntime], Awaitable[ChannelDescription]] | None = None
    #: What the console may ask this channel to change (ADR 0198) — an operator's action, answered
    #: with a JSON-able result or refused with :class:`ChannelActionRefused`.
    administer: Callable[[AgentRuntime, ChannelAction], Awaitable[Mapping[str, Any]]] | None = None
    #: What the console may read about one place, each behind its own launcher scope (ADR 0209) —
    #: never part of :class:`ChannelDescription`, which carries no transcript and no memory.
    location_reads: LocationReads | None = None


@dataclass(frozen=True)
class ChannelFact:
    """One thing a channel is configured with, as text; ``None`` reads *not set*."""

    label: str
    value: str | None
    help: str | None = None
    #: The value says whether a credential is set, never what it is.
    secret: bool = False

    @classmethod
    def credential(cls, label: str, value: str | None, help: str | None = None) -> ChannelFact:
        """A credential's presence: ``set`` when ``value`` is non-empty, *not set* otherwise."""
        return cls(label, "set" if value and value.strip() else None, help, secret=True)


@dataclass(frozen=True)
class ChannelEndpoint:
    """A URL another system must be told — a webhook, an OAuth redirect."""

    label: str
    url: str
    help: str | None = None


@dataclass(frozen=True)
class ChannelFile:
    """A file the channel generates for the system it connects to — an app manifest."""

    label: str
    filename: str
    content: str
    media_type: str = "text/plain"
    help: str | None = None


@dataclass(frozen=True)
class ChannelLink:
    """A page to open elsewhere — where the other system is set up."""

    label: str
    url: str
    help: str | None = None


@dataclass(frozen=True)
class ChannelLocation:
    """One shared location in a channel's medium, as the console lists it (ADR 0198) — a Slack channel
    or group DM. ``status`` is ``enabled``, ``disabled`` or ``requested`` (someone asked there and
    nobody enabled it); ``connections`` are the connection ids bound to it. Never a member list,
    never a credential.

    ``service_account`` names the account it executes as (ADR 0220), and ``service_account_disabled``
    whether that account is stopped; ``service_accounts`` are the names an operator may assign it to,
    and ``shared_with`` the labels of the other locations on the same account, which share its roles,
    grants, connections, memory and conversations.

    What the service account may reach is told in four parts, because an editor needs each as
    it is stored and none can be rebuilt from another: ``roles`` (its project roles), ``direct_scopes``
    and ``denied_scopes`` (what was granted or denied to it directly, beside the roles — ``None`` when
    nothing on the server records direct scopes) and ``scopes``, what all of that comes to in effect,
    for reading only. ``assignable_roles`` are the role names an editor may offer it.

    ``bindings`` say, connection by connection, how the location holds each (ADR 0202): ``credential`` —
    ``account`` (a grant of its own) or ``shared`` (a tenant-wide grant or a project key it was bound
    to) — and whether it is ``bound``, ``authorized`` (holds the connection's scope), ``available`` (a
    credential is there) and so ``effective`` (its next turn reaches it). ``connections`` are the bound
    ones' ids."""

    id: str
    label: str
    kind: str
    status: str
    roles: Sequence[str] = field(default_factory=tuple)
    scopes: Sequence[str] = field(default_factory=tuple)
    connections: Sequence[str] = field(default_factory=tuple)
    facts: Sequence[ChannelFact] = field(default_factory=tuple)
    direct_scopes: Sequence[str] | None = None
    denied_scopes: Sequence[str] | None = None
    assignable_roles: Sequence[str] = field(default_factory=tuple)
    bindings: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    #: Where each scope the location holds — or is denied — comes from (ADR 0209), for reading only:
    #: ``{"scope", "sources": ["role slack-location", "direct grant", …], "denied", "effective"}``.
    provenance: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    service_account: str | None = None
    service_account_disabled: bool = False
    service_accounts: Sequence[str] = field(default_factory=tuple)
    shared_with: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class ChannelKey:
    """One service account key a channel admits (ADR 0266), as the console lists it — never the
    secret. ``resource`` is where the key is accepted; ``prefix`` tells keys apart."""

    id: str
    label: str
    service_account: str
    prefix: str
    resource: str
    created_at: str | None = None
    created_by: str | None = None
    last_used_at: str | None = None


@dataclass(frozen=True)
class ChannelAction:
    """An operator's request to change a channel's administration (ADR 0198): ``name`` is one of the
    actions the channel's description lists, ``location`` the location it is about (when it is about one),
    ``arguments`` the rest, and ``by`` the operator's subject as the launcher stamped it — never
    something the browser said."""

    name: str
    by: str
    location: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LocationPage:
    """Which slice of a location's records the console asks for: ``offset``/``limit``, and a ``search``
    the channel matches case-insensitively where it says it does."""

    offset: int = 0
    limit: int = 25
    search: str = ""


@dataclass(frozen=True)
class LocationReads:
    """The console's reads about one place a channel administers (ADR 0209), kept apart from the
    channel's description and its actions because each is its own authority: the location's
    conversations (the index only — a transcript is read through the console's conversation viewer),
    its memory, and forgetting one memory entry. Each callable takes the runtime and the location id as
    the console named it; the channel resolves the location's own tenant and account from its records,
    never from the request, and refuses with :class:`ChannelActionRefused`."""

    conversations: Callable[[AgentRuntime, str, LocationPage], Awaitable[Mapping[str, Any]]] | None = None
    memory: Callable[[AgentRuntime, str, LocationPage], Awaitable[Mapping[str, Any]]] | None = None
    #: ``(runtime, location, memory_id, by)`` — ``by`` is the operator the launcher stamped.
    forget_memory: Callable[[AgentRuntime, str, str, str], Awaitable[Mapping[str, Any]]] | None = None


class ChannelActionRefused(Exception):
    """A channel will not do what the operator asked; ``str(exc)`` is the sentence the console shows."""


@dataclass(frozen=True)
class ChannelDescription:
    """What the console's Channels page shows about one channel (ADR 0181).

    ``problems`` are what keeps the channel from working as configured, one sentence each; an empty
    tuple means the channel knows of nothing wrong.
    """

    title: str
    summary: str | None = None
    facts: Sequence[ChannelFact] = field(default_factory=tuple)
    endpoints: Sequence[ChannelEndpoint] = field(default_factory=tuple)
    files: Sequence[ChannelFile] = field(default_factory=tuple)
    links: Sequence[ChannelLink] = field(default_factory=tuple)
    problems: Sequence[str] = field(default_factory=tuple)
    #: The shared locations the channel administers (ADR 0198), and the action names it answers.
    locations: Sequence[ChannelLocation] = field(default_factory=tuple)
    actions: Sequence[str] = field(default_factory=tuple)
    #: What an action may choose from — ``{"connections": [...], "roles": [...]}`` — as ids.
    options: Mapping[str, Sequence[str]] = field(default_factory=dict)
    #: The service account keys the channel admits (ADR 0266); minted and revoked through its actions.
    keys: Sequence[ChannelKey] = field(default_factory=tuple)
