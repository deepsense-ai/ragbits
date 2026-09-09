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

_REGISTRY_ATTR = "_rb2.sharing_options"


def register(app: Any, *, org_links: bool = True) -> None:
    """Configure sharing before app.fastapi(); individual invitations remain available."""
    if not isinstance(org_links, bool):
        raise TypeError("org_links must be a boolean")
    setattr(app, _REGISTRY_ATTR, org_links)


def extension() -> Extension:
    """The ``rb2.extensions`` entry point.

    Everything sharing contributes, in one place: the ``shares/*`` tables, the sweep that takes
    them out with an erased conversation, the management routes, the "Shared with you" enrichment,
    and the one access policy core asks about a conversation the caller does not own.

    Configuration announces org_links; hosts can disable that capability while keeping
    individual invitations. The same options gate routes, access and list enrichment.
    """
    options = SharingOptions()
    hooks = SharesHooks(options)

    def configure(app: Any) -> None:
        options.org_links = getattr(app, _REGISTRY_ATTR, True)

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
        configure=configure,
        config=lambda: {"org_links": options.org_links},
        hooks=hooks,
        access=lambda: SharesAccess(options),
        lifespan=_lifespan,
    )


__all__ = [
    "EXTENSION_ID",
    "SCHEMA",
    "ConversationShareStore",
    "erase_conversation",
    "erase_tenant",
    "extension",
    "register",
]
