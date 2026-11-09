"""Conversation-sharing routes and the ``/api/share-links/{token}`` lookup (ADR 0017), layered on
the per-user owner boundary.

Externally supplied ids follow ADR 0054: they travel in the query on GET/DELETE and in the JSON body
on POST/PATCH, never in a path segment.

Sharing is within-tenant and comes in two shapes, both carrying a permission the owner picks —
``read`` (view the transcript) or ``write`` (also continue the conversation). ``write`` exists only
where the host turned on ``allow_reply_grants``; otherwise it is refused here and capped to ``read``
wherever access is decided:

* **By email.** The invitee is granted directly. If they have signed in before, the grant lands on
  their ``user_id`` immediately; if they have not, it is parked as a *pending share* keyed by their
  address and claimed on their first verified sign-in. Nothing is mailed and no token is ever handed
  back — this deployment has no SMTP by design, and the recipient discovers the share in the app.
* **By org link.** One live link per conversation, redeemable by nobody: the link row *is* the grant
  for every member of the owner's tenant, evaluated on each read. Revoking it withdraws everyone's
  link-derived access at once.

This router only mints and manages grants. The reading — and the write gate on ``POST /agui`` —
happens in core, which never touches these tables: it asks its one
:class:`rb2.core.access.AccessPolicy` slot, and this extension answers through
:class:`rb2.shares.access.SharesAccess`, whose ``effective_permission`` is the single place the
owner / grant / org-link sources are combined (ADR 0059).

Every route requires a real, named principal and a user directory to name others with — the
router-level :func:`_require_named_principal` 503s the lot otherwise. "Share with a specific user"
is meaningless when the caller is the one synthetic ``dev`` principal the no-auth escape hatch hands
out, and unanswerable when no installed extension can say who anyone is (exactly the reasoning
``connections_router`` documents for the same guard).
"""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.config import share_actions_per_hour, share_lookups_per_hour
from rb2.ext.http import FixedWindowLimit, database, enforce_cap, extension_state, get_principal, principal_key
from rb2.ext.identity import UserDirectory, user_directory
from rb2.ext.record import AguiStore, Permission, owned_by, parse_permission

from .adapters import ShareEvent, notify_share, suggest_users
from .options import SharingOptions
from .store import EXTENSION_ID, ConversationShareStore

#: The most suggestions one query returns — an autocomplete, not a directory export.
SUGGEST_LIMIT = 10

# A deliberately liberal sanity check — a local part, an ``@``, and a dotted domain, none containing
# whitespace or ``@``. Not RFC-5322 (that needs a real validator and a dependency); just enough to
# reject a typo before it parks a pending share nobody will ever claim. Real verification is the
# recipient proving the address via a verified sign-in.
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _outside_org(tenant_key: str, email: str) -> bool:
    """Whether a pending share for ``email`` looks like it can never be claimed in this tenant.

    A pending share is claimed only by a principal whose *derived* tenant matches, and
    ``derive_tenant_key`` produces the verified Workspace ``hd`` domain — or, with no ``hd``, the
    user's own id, which nobody else can ever share. So two shapes are dead ends: a personal-account
    tenant (nobody else can join it at all), and a domain tenant invited at a different domain.

    A **warning, never a refusal.** Workspace domain aliases mean a legitimate colleague can carry an
    address whose domain differs from the primary ``hd``, and refusing those would break a real setup
    to prevent a typo. The owner gets told; the share is still parked.
    """
    if "@" not in email:
        return False
    if "." not in tenant_key:
        # Not a domain — the tenant key is a synthetic user id, so this is a personal account and
        # there is no one else who could ever sign in under it.
        return True
    return email.rsplit("@", 1)[-1].strip().lower() != tenant_key.strip().lower()


def _require_named_principal(request: Request, principal: Principal = Depends(get_principal)) -> UserDirectory:
    """Router-level dependency: the caller must be a real person, and this server must be able to
    name other people. Returns the directory, so no route re-derives it.

    Two ways to fail, one answer. An **anonymous** principal is the no-auth escape hatch's synthetic
    ``dev`` user: every caller collapses to it, so sharing with "a specific user" grants nothing.
    A **missing directory** means no installed extension keeps a user table, so there is no one to
    look an invitee up in. Both are configuration, not a bad request — hence 503 rather than 4xx.

    Evaluated per request, off the principal, rather than read from a process-global env var at
    import time: the same server can hand out a real principal on one request and an anonymous one
    on the next, and only the second should be refused.
    """
    directory = user_directory(request.app)
    if principal.anonymous or directory is None:
        raise HTTPException(
            status_code=503,
            detail="Conversation sharing requires real authentication",
        )
    return directory


# --- request/response shapes ---------------------------------------------------------------------

# The wire vocabulary for a permission. A closed Literal (unlike the deliberately open DB column):
# an unrecognised value from a client is a bug in the client, and a 422 naming the two options is a
# better answer than silently storing something the read path will later degrade to 'read'.
PermissionName = Literal["read", "write"]


class InviteRequest(BaseModel):
    """Who to invite, and at what permission.

    ``extra="forbid"``: identity comes from the :class:`Principal`, never the payload, so a client
    must not be able to smuggle a ``tenant_id``/``user_id`` past the endpoint on the chance
    something downstream reads it. A stray field is a bug in the client and answering 422 says so,
    where silently dropping it hides the mistake until it matters.
    """

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1)
    # Capped at the RFC 5321 maximum address length (64 local + "@" + 255 domain) so an oversized body
    # is rejected as a 422 at the boundary, before the regex check ever sees it — the regex is linear,
    # but there's no reason to run it (or store a row) for input no real address can reach.
    email: str = Field(max_length=320)
    permission: PermissionName = "read"
    # Whether the application's notifier announces this share, and what the owner wrote to go with
    # it. Both are ignored when the host configured no notifier (`features.shares.notifies`).
    notify: bool = True
    note: str | None = Field(default=None, max_length=500)


class SharePermissionRequest(BaseModel):
    """A permission change on an existing grant. ``extra="forbid"`` for the reason
    :class:`InviteRequest` gives."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1)
    grantee_user_id: str = Field(min_length=1)
    permission: PermissionName


class ShareLinkRequest(BaseModel):
    """Minting or re-permissioning the org link. ``extra="forbid"`` for the reason
    :class:`InviteRequest` gives."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1)
    permission: PermissionName


async def _require_owner(db, tenant_id: str, conversation_id: str, principal: Principal) -> dict:
    """404 unless ``principal`` owns a live conversation of that id — the gate on the owner-only
    management reads (listing grantees/links). The mint/grant/revoke store methods enforce
    ownership themselves via their owner checks; this is for the read that otherwise can't tell
    "not yours" from "yours but empty"."""
    row = await AguiStore(db).aget_conversation(tenant_id, conversation_id)
    if row is None or not owned_by(row["user_id"], principal.user_id, allow_null_owner=False):
        raise HTTPException(status_code=404, detail="unknown conversation")
    return row


def _background_tasks(request: Request) -> set[asyncio.Task] | None:
    """The server's tracked background tasks, from the extension's state (ADR 0256) — ``None``
    for an app built without the serve lifespan."""
    state = extension_state(request, EXTENSION_ID, required=False)
    return state.background_tasks if state is not None else None


def shares_router(options: SharingOptions | None = None) -> APIRouter:
    """The sharing routes over their own pair of hourly caps — one router per app, like
    ``WebSurface.router()``.

    The caps live in this closure rather than at module level for the reason ADR 0049 gives about
    the login throttle: a counter belongs to the thing it protects, and two apps built in one
    process (every test that does, and an embedding host running several servers at once) must not
    share a window — nor may building the second app reset the first one's in-flight counters.

    Per-user caps, and two of them (ADR 0058), because the acts differ in kind and so does their
    honest ceiling: **minting** a grant is deliberate and rare, and each invite to an address with
    no account yet parks a row that outlives the request by RAGBITS_PENDING_SHARE_TTL_DAYS;
    **resolving** a link is ordinary reading, once per open of a shared URL.

    What the lookup cap is *not* for: guessing tokens. A link token is
    ``secrets.token_urlsafe(32)``, so the space is not searchable at any rate a cap would change —
    the guard bounds the per-request database read, nothing more. Revoking and listing stay
    uncapped: both are idempotent and neither grows a table.
    """
    options = options or SharingOptions()
    router = APIRouter(tags=["shares"], dependencies=[Depends(_require_named_principal)])
    share_actions = FixedWindowLimit(share_actions_per_hour)
    share_lookups = FixedWindowLimit(share_lookups_per_hour)

    def _refuse_write(permission: Permission) -> None:
        """403 a ``write`` request while the host has reply grants off. Refusing — rather than
        quietly storing ``read`` — keeps the owner from believing someone can reply."""
        if permission is Permission.WRITE and not options.allow_reply_grants:
            raise HTTPException(status_code=403, detail="Granting write access is disabled")

    # --- per-conversation management (owner only) ----------------------------------------------------

    @router.post("/api/conversations/invites")
    async def invite_to_conversation(
        body: InviteRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
        directory: UserDirectory = Depends(_require_named_principal),
    ) -> dict:
        """Invite a collaborator by email at ``read`` or ``write`` (403 for ``write`` unless the host enabled
        ``allow_reply_grants``) — owner only; every non-owner outcome is a 404, before the email is even looked at.

        If the invitee has signed in before and is in this tenant, they are granted immediately
        (``{"status": "granted"}``) and will see the conversation under "shared with you", badged as new.
        If they are in another tenant, 400. If no signed-in user has that email — or we can't yet confirm
        their tenant — the share is parked as *pending* (``{"status": "pending"}``) and claimed the first
        time that address signs in with a verified email. **No token is ever returned**: there is nothing
        for the owner to relay, and nothing that grants access to whoever ends up holding it.

        Re-inviting someone updates their permission. Inviting yourself is a no-op grant. A pending
        result carries ``outside_org`` when the address looks unable to ever join this organization, so
        the owner is not left watching an invite that can never resolve.
        """
        # Before the email is looked at or a conversation is read: a refused request should cost the
        # server nothing, and this is the route that parks rows on somebody else's address.
        enforce_cap(
            share_actions, principal_key(principal), detail="too many sharing changes recently; try again later"
        )
        conversation_id = body.conversation_id
        email = body.email.strip()
        if not email:
            raise HTTPException(status_code=400, detail="email must not be empty")
        if not _EMAIL_RE.fullmatch(email):
            raise HTTPException(status_code=400, detail="that doesn't look like an email address")
        permission = Permission(body.permission)
        tenant_id = principal.tenant_key
        db = database(request)
        # Ownership gates the whole route, ahead of any branch: the self-invite short-circuit below
        # must not hand a non-owner a fake "granted" for a conversation that reads as 404 to them
        # everywhere else. The store-level owner guards stay as defense-in-depth.
        row = await _require_owner(db, tenant_id, conversation_id, principal)
        _refuse_write(permission)
        if options.recipient_domains is not None and email.rsplit("@", 1)[-1].lower() not in options.recipient_domains:
            raise HTTPException(status_code=422, detail="Recipient email domain is not allowed for this application")
        shares = ConversationShareStore.for_options(db, options)
        grantee = await directory.get_user_by_email(email)
        note = (body.note or "").strip() or None
        announce = options.notify is not None and body.notify

        async def _event(status: str, recipient_user_id: str | None) -> ShareEvent:
            # The principal carries no display name; the directory does. One lookup, only on the
            # path that notifies, so a deployment with no notifier pays nothing for it.
            owner = (await directory.get_users_by_ids([principal.user_id])).get(principal.user_id)
            return ShareEvent(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                conversation_title=row.get("title"),
                owner_user_id=principal.user_id,
                owner_email=principal.email or (owner.email if owner else None),
                owner_name=owner.name if owner else None,
                recipient_email=email.lower(),
                recipient_user_id=recipient_user_id,
                permission=permission.value,
                status=status,  # type: ignore[arg-type]
                note=note,
            )

        # A known user in a *different* tenant can never read this conversation (their reads are
        # tenant-scoped), so refuse plainly rather than grant something that would never resolve.
        if grantee is not None and grantee.tenant_key is not None and grantee.tenant_key != tenant_id:
            raise HTTPException(status_code=400, detail="that user belongs to another organization")

        # Known, same tenant (or their tenant is confirmable as this one): grant now.
        if grantee is not None and grantee.tenant_key == tenant_id:
            if grantee.user_id == principal.user_id:
                return {"status": "granted", "permission": permission.value}  # inviting yourself
            granted = await asyncio.to_thread(
                shares.create_share, tenant_id, conversation_id, grantee.user_id, principal.user_id, permission
            )
            if not granted:
                raise HTTPException(status_code=404, detail="unknown conversation")
            # Told after the grant is stored, never before: the notifier is an outlet, and a
            # message announcing access that then failed to land would be worse than silence.
            if announce:
                notify_share(_background_tasks(request), options.notify, await _event("granted", grantee.user_id))
            return {
                "status": "granted",
                "grantee_user_id": grantee.user_id,
                "permission": permission.value,
            }

        # Unknown user, or one whose tenant we can't confirm yet: park it until they sign in.
        parked = await asyncio.to_thread(
            shares.upsert_pending_share, tenant_id, conversation_id, email, principal.user_id, permission
        )
        if not parked:
            raise HTTPException(status_code=404, detail="unknown conversation")
        if announce:
            notify_share(_background_tasks(request), options.notify, await _event("pending", None))
        return {
            "status": "pending",
            "email": email.lower(),
            "permission": permission.value,
            # A pending share is only ever claimed by someone whose derived tenant matches this one,
            # so an address that cannot land here waits forever and the owner would never learn why.
            # Advisory only — see `_outside_org` on why this is not a refusal. An application that
            # names its recipient domains has already refused every other address above, and its
            # tenant key need not be a domain at all, so the guess has nothing left to add.
            "outside_org": options.recipient_domains is None and _outside_org(tenant_id, email),
        }

    @router.get("/api/conversations/shares")
    async def list_conversation_shares(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
        directory: UserDirectory = Depends(_require_named_principal),
    ) -> dict:
        """Who and what can reach this conversation (owner only): the owner, current grantees with their
        permission (and display name/email where known, and when they first opened it), addresses still
        waiting for a first sign-in, and the org link if one is live."""
        tenant_id = principal.tenant_key
        db = database(request)
        await _require_owner(db, tenant_id, conversation_id, principal)
        shares = ConversationShareStore.for_options(db, options)
        grants = await asyncio.to_thread(shares.list_shares, tenant_id, conversation_id, principal.user_id)
        pending = await asyncio.to_thread(shares.list_pending_shares, tenant_id, conversation_id, principal.user_id)
        link = (
            await asyncio.to_thread(shares.get_org_link, tenant_id, conversation_id, principal.user_id)
            if options.org_links
            else None
        )
        identities = await directory.get_users_by_ids([principal.user_id, *(g["grantee_user_id"] for g in grants)])
        owner = identities.get(principal.user_id)

        def _grantee(g: dict) -> dict:
            who = identities.get(g["grantee_user_id"])
            return {
                "grantee_user_id": g["grantee_user_id"],
                "name": who.name if who else None,
                "email": who.email if who else None,
                "permission": parse_permission(g["permission"]).value,
                "created_at": g["created_at"].isoformat(),
                "opened_at": g["seen_at"].isoformat() if g.get("seen_at") else None,
            }

        return {
            "owner": {
                "user_id": principal.user_id,
                "name": owner.name if owner else None,
                "email": principal.email or (owner.email if owner else None),
            },
            "shares": [_grantee(g) for g in grants],
            "pending": [
                {
                    "email": p["email"],
                    "permission": parse_permission(p["permission"]).value,
                    "created_at": p["created_at"].isoformat(),
                }
                for p in pending
            ],
            "link": {"token": link["token"], "permission": link["permission"].value} if link else None,
        }

    @router.patch("/api/conversations/shares", status_code=204)
    async def set_conversation_share_permission(
        body: SharePermissionRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> Response:
        """Change an existing grantee between read and can-reply. Owner-scoped in the store (the
        ``granted_by`` match), and 404 if there is no such grant — flipping the permission of someone who
        was never invited is a mistake, not a way to invite them."""
        _refuse_write(Permission(body.permission))
        tenant_id = principal.tenant_key
        updated = await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).update_share_permission,
            tenant_id,
            body.conversation_id,
            body.grantee_user_id,
            principal.user_id,
            Permission(body.permission),
        )
        if not updated:
            raise HTTPException(status_code=404, detail="unknown share")
        return Response(status_code=204)

    @router.delete("/api/conversations/shares", status_code=204)
    async def revoke_conversation_share(
        conversation_id: Annotated[str, Query(min_length=1)],
        grantee_user_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> Response:
        """Revoke a grantee's access. Idempotent (204 whether or not a grant existed) and owner-scoped:
        the store deletes only where ``granted_by`` is the caller, so a non-owner's request is a silent
        no-op that reveals nothing. The org link is unaffected — revoke that separately."""
        tenant_id = principal.tenant_key
        await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).delete_share,
            tenant_id,
            conversation_id,
            grantee_user_id,
            principal.user_id,
        )
        return Response(status_code=204)

    @router.delete("/api/conversations/pending-shares", status_code=204)
    async def cancel_pending_share(
        conversation_id: Annotated[str, Query(min_length=1)],
        email: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> Response:
        """Withdraw an invite that is still waiting for its recipient's first sign-in. Idempotent and
        owner-scoped, exactly like revoking a grant."""
        tenant_id = principal.tenant_key
        await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).delete_pending_share,
            tenant_id,
            conversation_id,
            email,
            principal.user_id,
        )
        return Response(status_code=204)

    @router.post("/api/conversations/share-links")
    async def create_conversation_share_link(
        body: ShareLinkRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """Mint the conversation's org link, or re-permission the one it already has — anyone in the
        owner's organization who opens it gets access at that permission, with no redemption step. Owner
        only. Returns the opaque token; the frontend builds the shareable URL from its own origin.

        Changing read↔write keeps the existing token, so a URL already circulating in a channel keeps
        working. Rotating it is deliberately a separate act: revoke, then create.
        """
        if not options.org_links:
            raise HTTPException(status_code=403, detail="Organization-wide links are disabled")
        _refuse_write(Permission(body.permission))
        enforce_cap(
            share_actions, principal_key(principal), detail="too many sharing changes recently; try again later"
        )
        tenant_id = principal.tenant_key
        link = await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).upsert_org_link,
            tenant_id,
            body.conversation_id,
            principal.user_id,
            Permission(body.permission),
        )
        if link is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return {"token": link["token"], "permission": link["permission"].value}

    @router.delete("/api/conversations/share-links", status_code=204)
    async def revoke_conversation_share_link(
        conversation_id: Annotated[str, Query(min_length=1)],
        token: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> Response:
        """Revoke the org link (idempotent, owner-scoped). Because the link *is* the grant, this
        immediately withdraws it from everyone who was reaching the conversation through it. Per-person
        grants are untouched — those are revoked per person."""
        tenant_id = principal.tenant_key
        await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).revoke_link,
            tenant_id,
            conversation_id,
            token,
            principal.user_id,
        )
        return Response(status_code=204)

    @router.delete("/api/conversations/shared", status_code=204)
    async def leave_shared_conversation(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> Response:
        """Walk away from a conversation somebody shared with me: drop the grant addressed to the
        caller. The recipient's side of revoking — the owner is not asked and not told. Idempotent
        (204 whether or not a grant existed): a 404 here would tell a non-grantee whether a grant
        exists, the same oracle the owner-side deletes refuse to be. The org link is untouched."""
        await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).leave_share,
            principal.tenant_key,
            conversation_id,
            principal.user_id,
        )
        return Response(status_code=204)

    # --- naming people (the share dialog's autocomplete) ---------------------------------------------

    # Under the share routes, not `/api/users/...`: behind the launcher every `/api/users` path is
    # the console's own user management and never reaches the project (ADR 0216).
    @router.get("/api/conversations/share-suggestions")
    async def suggest_share_recipients(
        request: Request,
        q: Annotated[str, Query(max_length=320)] = "",
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """People the caller may mean, for a partial name or address — answered by the
        application's suggester (``shares(suggest_users=...)``), or an empty list when none is
        configured, which is what ``features.shares.user_suggest: false`` already told the dialog.
        Never a directory export: at most ``SUGGEST_LIMIT`` rows, and the caller themselves is
        left out (there is nothing to share with yourself)."""
        query = q.strip()
        found = await suggest_users(options.suggest_users, principal, query, limit=SUGGEST_LIMIT + 1)
        mine = (principal.email or "").lower()
        users = [u for u in found if (u.get("email") or "").lower() != mine and u.get("user_id") != principal.user_id]
        return {"users": users[:SUGGEST_LIMIT]}

    # --- opening a shared link (any authenticated same-tenant principal) -----------------------------

    @router.get("/api/share-links/{token}")
    async def resolve_share_link(token: str, request: Request, principal: Principal = Depends(get_principal)) -> dict:
        """Resolve a shared URL's token to the conversation it points at, so the app knows what to open.

        Grants nothing: the caller then loads the conversation normally, and the org-link branch of
        ``effective_permission`` is what admits them. An unknown, revoked, or other-organization token
        404s — all indistinguishable, since a token is unguessable and the only way to probe here is to
        already hold one.
        """
        if not options.org_links:
            raise HTTPException(status_code=404, detail="this link is no longer valid")
        enforce_cap(
            share_lookups, principal_key(principal), detail="too many share-link lookups recently; try again later"
        )
        conversation_id = await asyncio.to_thread(
            ConversationShareStore.for_options(database(request), options).resolve_link, token, principal.tenant_key
        )
        if conversation_id is None:
            raise HTTPException(status_code=404, detail="this link is no longer valid")
        return {"conversation_id": conversation_id}

    return router
