"""Conversation sharing for the ragbits serving layer — a serve extension (ADR 0059).

A conversation reaches someone who does not own it in exactly three ways — a per-person grant, the
conversation's org link, or a pending invite claimed on first verified sign-in — and all three live
here rather than in core. Installing this distribution is what turns sharing on; without it core's
``OwnerOnlyAccess`` default gives a conversation to its owner and nobody else.

The entry point below contributes core-space **routers** (share management and the share-link
lookup), the ``shares/*`` **schema**, the ``on_erase`` sweep so access dies with the conversation
it belonged to, the ``augment_conversation_list`` read hook for the "Shared with you" section, and
the one **access policy** core asks about a conversation the caller does not own.

Sharing needs a real, named principal and a user directory to name other people with. Both arrive
through :mod:`rb2.serve.identity` — this package imports nothing from ``rb2-auth``, so any
identity contributor serves it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Policy, Server, ServerContext, WebSurface
from rb2.ext.identity import user_directory

from .access import SharesAccess, SharesReads
from .adapters import ShareEvent, ShareNotifier, SharesState, SuggestedUser, UserSuggester
from .options import SharingOptions
from .router import shares_router
from .store import EXTENSION_ID, SCHEMA, ConversationShareStore, erase_conversation, erase_tenant


def shares(
    *,
    org_links: bool = True,
    allow_reply_grants: bool = False,
    suggest_users: UserSuggester | None = None,
    notify: ShareNotifier | None = None,
    recipient_domains: tuple[str, ...] | None = None,
    recipient_note: str | None = None,
) -> Extension:
    """The sharing extension, configured — what a host hands to ``app.use()`` (ADR 0098)::

        from rb2.shares import shares
        app.use(shares(org_links=False, suggest_users=directory.search, notify=slack.share_dm))

    ``recipient_domains`` optionally restricts individual invites to exact email domains.
    ``None`` leaves domains unrestricted; an empty tuple disables individual invitations.

    Everything sharing contributes, in one place: the ``shares/*`` tables, the sweep that takes
    them out with an erased conversation, the management routes, the "Shared with you" enrichment,
    and the one access policy core asks about a conversation the caller does not own.

    ``org_links`` is whether a conversation can carry a standing grant to every principal in its
    tenant. Off, individual invitations remain available. The same options object gates the
    routes, the access policy and the list enrichment, and is published as
    ``features.shares.org_links`` — the option lives in the extension object, never on the app.

    ``allow_reply_grants`` is whether an owner may let a recipient continue the conversation, not
    only read it. On, it only *permits* the choice: each share is still ``read`` unless its owner
    picks ``write``. Off — the default — it is off for everyone: ``write`` is refused on the invite,
    permission and org-link routes, and every non-owner is capped at ``read`` wherever access is
    decided, including grants stored while it was on (they are left in place and apply again if
    it is switched back). The owner is unaffected. Published as ``features.shares.allow_reply_grants``.

    ``suggest_users`` and ``notify`` are the two application seams (:mod:`rb2.shares.adapters`):
    the address-book search behind ``GET /api/conversations/share-suggestions`` (published as
    ``features.shares.user_suggest``), and the outlet told after a grant lands or an invite is
    parked. Both default to nothing — sharing works without them, the dialog just offers a plain
    email field and nobody outside the app is told. With a notifier the owner chooses per invite
    whether it runs and may add a note it carries (``features.shares.notifies``).

    ``recipient_note`` is the application's one-line answer to "what will they see?", shown in the
    share dialog (``features.shares.recipient_note``) — what a recipient can reach depends on what
    the application keeps in a conversation, which this extension cannot know.
    """
    if not isinstance(org_links, bool):
        raise TypeError("org_links must be a boolean")
    if not isinstance(allow_reply_grants, bool):
        raise TypeError("allow_reply_grants must be a boolean")
    if suggest_users is not None and not callable(suggest_users):
        raise TypeError("suggest_users must be an async callable (see rb2.shares.adapters.UserSuggester)")
    if notify is not None and not callable(notify):
        raise TypeError("notify must be an async callable (see rb2.shares.adapters.ShareNotifier)")
    if recipient_domains is not None:
        if isinstance(recipient_domains, str) or any(
            not isinstance(domain, str) or not domain.strip() or "@" in domain or "/" in domain
            for domain in recipient_domains
        ):
            raise ValueError("recipient_domains must contain domain names without @ or paths")
        recipient_domains = tuple(domain.strip().lower() for domain in recipient_domains)
    if recipient_note is not None and (not isinstance(recipient_note, str) or not recipient_note.strip()):
        raise ValueError("recipient_note must be a non-empty string")
    options = SharingOptions(
        org_links=org_links,
        allow_reply_grants=allow_reply_grants,
        suggest_users=suggest_users,
        notify=notify,
        recipient_domains=recipient_domains,
        recipient_note=recipient_note.strip() if recipient_note else None,
    )
    reads = SharesReads(options)

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext):
        # Resolved here rather than handed in by core: the app has its identity contribution by
        # the time extension lifespans are entered, and naming the people shares already deals in
        # is this extension's own business. `None` — no identity extension — is coherent: raw ids
        # show where a display name would go. `user_directory` reads core's own slot off the host.
        reads.bind_directory(user_directory(ctx.app))
        yield SharesState(background_tasks=ctx.background_tasks)

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(
            # Called here, not at module scope: the caps live in the router's closure (ADR 0049 /
            # ADR 0058), so each app build — each `extension()` call — gets its own counters.
            routers=[shares_router(options)],
            config=lambda: {
                "org_links": options.org_links,
                "allow_reply_grants": options.allow_reply_grants,
                "user_suggest": options.user_suggest,
                "notifies": options.notify is not None,
                "recipient_note": options.recipient_note,
                "recipient_domains": (
                    list(options.recipient_domains) if options.recipient_domains is not None else None
                ),
            },
            lifespan=_lifespan,
            conversation_reads=reads,
        ),
        policy=Policy(access=lambda: SharesAccess(options)),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


def extension() -> Extension:
    """The ``rb2.extensions`` entry point with default sharing options."""
    return shares()


__all__ = [
    "EXTENSION_ID",
    "SCHEMA",
    "ConversationShareStore",
    "ShareEvent",
    "ShareNotifier",
    "SharesState",
    "SuggestedUser",
    "UserSuggester",
    "erase_conversation",
    "erase_tenant",
    "extension",
    "shares",
]
