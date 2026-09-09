"""Conversation sharing for the ragbits serving layer — a serve extension (ADR 0059).

A conversation reaches someone who does not own it in exactly three ways — a per-person grant, the
conversation's org link, or a pending invite claimed on first verified sign-in — and all three live
here rather than in core. Installing this distribution is what turns sharing on; without it core's
``OwnerOnlyAccess`` default gives a conversation to its owner and nobody else.

The entry point below contributes core-space **routers** (share management and the share-link
lookup), the ``shares/*`` **schema**, the ``on_erase`` sweep so access dies with the conversation
it belonged to, an ``augment_conversation_list`` hook for the "Shared with you" section, and the
one **access policy** core asks about a conversation the caller does not own.

Sharing needs a real, named principal and a user directory to name other people with. Both arrive
through :mod:`rb2.serve.identity` — this package imports nothing from ``rb2-auth``, so any
identity contributor serves it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from rb2.core.extension import Extension
from rb2.serve.identity import user_directory

from .access import SharesAccess, SharesHooks
from .options import SharingOptions
from .router import shares_router
from .store import EXTENSION_ID, SCHEMA, ConversationShareStore, erase_conversation, erase_tenant


def shares(*, org_links: bool = True) -> Extension:
    """The sharing extension, configured — what a host hands to ``app.use()`` (ADR 0098)::

        from rb2.shares import shares
        app.use(shares(org_links=False))

    Everything sharing contributes, in one place: the ``shares/*`` tables, the sweep that takes
    them out with an erased conversation, the management routes, the "Shared with you" enrichment,
    and the one access policy core asks about a conversation the caller does not own.

    ``org_links`` is the one option: whether a conversation can carry a standing grant to every
    principal in its tenant. Off, individual invitations remain available. The same options
    object gates the routes, the access policy and the list enrichment, and is published as
    ``features.shares.org_links`` — the option lives in the extension object, never on the app.
    """
    if not isinstance(org_links, bool):
        raise TypeError("org_links must be a boolean")
    options = SharingOptions(org_links=org_links)
    hooks = SharesHooks(options)

    @asynccontextmanager
    async def _lifespan(fastapi_app: Any):
        # Resolved here rather than handed in by core: the app has its identity contribution by
        # the time extension lifespans are entered, and naming the people shares already deals in
        # is this extension's own business. `None` — no identity extension — is coherent: raw ids
        # show where a display name would go.
        hooks.bind_directory(user_directory(fastapi_app))
        yield

    return Extension(
        id=EXTENSION_ID,
        schema=SCHEMA,
        on_erase=erase_conversation,
        on_tenant_erase=erase_tenant,
        # Called here, not at module scope: the caps live in the router's closure (ADR 0049 /
        # ADR 0058), so each app build — each `extension()` call — gets its own counters.
        routers=[shares_router(options)],
        config=lambda: {"org_links": options.org_links},
        hooks=hooks,
        access=lambda: SharesAccess(options),
        lifespan=_lifespan,
    )


def extension() -> Extension:
    """The ``rb2.extensions`` entry point: sharing with every option at its default. Installed
    is on; a host that wants otherwise overrides this object with ``app.use(shares(...))``."""
    return shares()


__all__ = [
    "EXTENSION_ID",
    "SCHEMA",
    "ConversationShareStore",
    "erase_conversation",
    "erase_tenant",
    "extension",
    "shares",
]
